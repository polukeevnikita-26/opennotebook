"""Local model connections and bounded HTTP adapters for grounded answers."""
import json
import ipaddress
import os
import tempfile
from pathlib import Path
from threading import RLock
from typing import Literal
from urllib.parse import quote, urlsplit
from uuid import uuid4

import requests
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from open_notebook.config import Settings
from open_notebook.services.codex import CodexClient
from open_notebook.services.rag import Draft, GroundedDraft, OllamaClient, _RESPONSE_BYTES, system_prompt
from open_notebook.sources.base import SourceError

Protocol = Literal["openai-chat", "openai-responses", "anthropic", "gemini"]
CATALOG = json.loads(Path(__file__).with_name("provider_catalog.json").read_text(encoding="utf-8"))
# SDKs with no endpoint in Models.dev have documented HTTP defaults here.
DEFAULTS = {
    "openai": ("openai-responses", "https://api.openai.com/v1"),
    "anthropic": ("anthropic", "https://api.anthropic.com/v1"),
    "google": ("gemini", "https://generativelanguage.googleapis.com/v1beta"),
    "groq": ("openai-chat", "https://api.groq.com/openai/v1"),
    "mistral": ("openai-chat", "https://api.mistral.ai/v1"),
    "xai": ("openai-chat", "https://api.x.ai/v1"),
    "cerebras": ("openai-chat", "https://api.cerebras.ai/v1"),
    "deepinfra": ("openai-chat", "https://api.deepinfra.com/v1/openai"),
    "togetherai": ("openai-chat", "https://api.together.xyz/v1"),
    "perplexity": ("openai-chat", "https://api.perplexity.ai"),
    "venice": ("openai-chat", "https://api.venice.ai/api/v1"),
    "aihubmix": ("openai-chat", "https://aihubmix.com/v1"),
}
CHAT_PACKAGES = {"@ai-sdk/openai-compatible", "@ai-sdk/openai", "@openrouter/ai-sdk-provider"}


def provider_catalog():
    entries = []
    for provider in CATALOG["providers"]:
        protocol, endpoint = DEFAULTS.get(provider["id"], (None, provider["api"]))
        if protocol is None and endpoint:
            if provider["package"] in CHAT_PACKAGES:
                protocol = "openai-chat"
            elif provider["package"] == "@ai-sdk/anthropic":
                protocol = "anthropic"
        needs_endpoint = bool(endpoint and any(c in endpoint for c in "{}$<>"))
        entries.append({**provider, "protocol": protocol, "base_url": "" if needs_endpoint else endpoint or "",
                        "supported": protocol is not None, "requires_endpoint": needs_endpoint})
    return {**CATALOG, "providers": entries}


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    provider_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9._-]+$")
    protocol: Protocol
    base_url: str = Field(min_length=1, max_length=2000)
    model: str = Field(min_length=1, max_length=300)
    api_key: SecretStr | None = Field(default=None, repr=False)
    json_mode: bool = True

    @field_validator("base_url")
    @classmethod
    def endpoint(cls, value):
        try:
            url = urlsplit(value)
            port = url.port
        except ValueError:
            raise ValueError("Укажите корректный адрес API.") from None
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not url.hostname or url.username or url.password or url.query or url.fragment
                or url.scheme not in ({"http", "https"} if local else {"https"})
                or any(c.isspace() or ord(c) < 32 or c in "{}<>" for c in value) or port == 0):
            raise ValueError("Нужен HTTPS-адрес API без ключа, параметров и пароля; HTTP разрешён для localhost.")
        return value.rstrip("/")

    @field_validator("api_key")
    @classmethod
    def key(cls, value):
        if value is not None:
            text = value.get_secret_value().strip()
            if len(text) > 4096 or any(ord(c) < 32 or ord(c) > 126 for c in text):
                raise ValueError("Некорректный формат API-ключа.")
            return SecretStr(text)
        return value


class ConnectionView(BaseModel):
    id: str
    name: str
    provider_id: str
    protocol: str
    base_url: str
    model: str
    has_api_key: bool
    json_mode: bool
    builtin: bool = False


class ConnectionsView(BaseModel):
    active_connection_id: str
    connections: list[ConnectionView]


class HTTPModel:
    def __init__(self, connection: dict, *, local_schema: bool = False):
        self.connection = connection
        self.model = f"{connection['provider_id']}/{connection['model']}"
        self.local_schema = local_schema
        host = urlsplit(connection["base_url"]).hostname or ""
        try:
            local = ipaddress.ip_address(host).is_private
        except ValueError:
            local = host.casefold() == "localhost" or host.casefold().endswith(".localhost")
        # Provider tokenizers and actual model windows are not known here.
        # A conservative byte budget leaves room for instructions and output
        # under the requested 500k-token ceiling; it is not a token counter.
        self.full_context_bytes = 480_000 if not local and not local_schema else 0

    def generate(self, prompt: str, *, schema: type[Draft] = GroundedDraft) -> Draft:
        c = self.connection
        specification = schema.model_json_schema()
        system = system_prompt(schema)
        if not self.local_schema:
            system += "\nReturn only JSON matching this schema: " + json.dumps(specification)
        headers = {"Content-Type": "application/json"}
        key = c.get("api_key", "")
        protocol = c["protocol"]
        if protocol == "anthropic":
            if key:
                headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
            suffix = "/messages"
            payload = {"model": c["model"], "max_tokens": 4096, "system": system,
                       "messages": [{"role": "user", "content": prompt}]}
        elif protocol == "gemini":
            if key:
                headers["x-goog-api-key"] = key
            suffix = f"/models/{quote(c['model'], safe='')}:generateContent"
            payload = {"systemInstruction": {"parts": [{"text": system}]},
                       "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                       "generationConfig": {"maxOutputTokens": 4096}}
            if c["json_mode"]:
                payload["generationConfig"]["responseMimeType"] = "application/json"
        else:
            if key:
                headers["Authorization"] = f"Bearer {key}"
            if protocol == "openai-responses":
                suffix = "/responses"
                payload = {"model": c["model"], "instructions": system, "input": prompt,
                           "max_output_tokens": 4096, "store": False}
                if c["json_mode"]:
                    payload["text"] = {"format": {"type": "json_schema", "name": "grounded_answer",
                                                  "strict": True, "schema": specification}}
            else:
                suffix = "/chat/completions"
                payload = {"model": c["model"], "stream": False, "max_tokens": 4096,
                           "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
                if c["json_mode"]:
                    payload["response_format"] = {"type": "json_object"}
                if self.local_schema:
                    payload.update(temperature=0, max_tokens=650)
                    payload["response_format"] = {"type": "json_schema", "schema": specification}
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.post(c["base_url"] + suffix, json=payload, headers=headers,
                                  timeout=(10, 120), allow_redirects=False, stream=True) as response:
                    if not 200 <= response.status_code < 300:
                        # Provider bodies can echo credentials or prompts; never expose them.
                        status = response.status_code
                        code = "provider_auth_failed" if status in {401, 403} else "model_request_failed"
                        advice = "Проверьте API-ключ и доступ к модели." if status in {401, 403} else (
                            "Проверьте лимиты и баланс." if status == 429 else "Проверьте адрес API, модель и выбранный формат.")
                        raise SourceError(code, f"Провайдер вернул HTTP {status}. {advice}", {"http_status": status})
                    body = bytearray()
                    for chunk in response.iter_content(chunk_size=8192):
                        if len(body) + len(chunk) > _RESPONSE_BYTES:
                            raise SourceError("model_output_invalid", "Ответ провайдера превышает допустимый размер.")
                        body.extend(chunk)
        except requests.Timeout as exc:
            raise SourceError("model_timeout", "Провайдер не ответил за отведённое время.") from exc
        except requests.RequestException as exc:
            raise SourceError("provider_unavailable", "Не удалось подключиться к API провайдера. Проверьте адрес и сеть.") from exc
        try:
            data = json.loads(body)
            if protocol == "anthropic":
                text = "".join(block["text"] for block in data["content"] if block["type"] == "text")
            elif protocol == "gemini":
                text = "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"] if not part.get("thought"))
            elif protocol == "openai-responses":
                text = "".join(part["text"] for item in data["output"] if item["type"] == "message"
                               for part in item["content"] if part["type"] == "output_text")
            else:
                text = data["choices"][0]["message"]["content"]
            # Some compatible endpoints wrap JSON in Markdown despite the requested format.
            text = text.strip()
            if text.startswith("```") and text.endswith("```"):
                text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            return schema.model_validate_json(text)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            raise SourceError("model_output_invalid", "Провайдер не вернул корректный JSON с утверждениями и цитатами.") from exc


class ModelConnections:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.path = settings.data_dir / "model-connections.json"
        self.lock = RLock()
        self.profiles: dict[str, dict] = {}
        self.active = {"codex": "chatgpt"}.get(settings.rag_backend, settings.rag_backend)
        if self.path.exists():
            try:
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                for ident, profile in stored["connections"].items():
                    clean = ConnectionInput.model_validate(profile)
                    self.profiles[ident] = self._private(clean)
                builtin = {"chatgpt", "ollama"}
                if settings.llamacpp_port is not None:
                    builtin.add("llamacpp")
                if stored["active"] not in builtin | self.profiles.keys():
                    raise ValueError("Unknown active connection")
                self.active = stored["active"]
                self.path.chmod(0o600)
            except (OSError, ValueError, KeyError, TypeError):
                raise SourceError("provider_settings_invalid", "Не удалось прочитать model-connections.json; настройки не перезаписаны.") from None

    @staticmethod
    def _private(payload):
        data = payload.model_dump(exclude={"api_key"})
        data["api_key"] = payload.api_key.get_secret_value() if payload.api_key else ""
        return data

    def _persist(self, profiles, active):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".model-connections-", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump({"version": 1, "active": active, "connections": profiles}, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)

    def view(self):
        with self.lock:
            builtin = [ConnectionView(id="chatgpt", name="ChatGPT — подписка", provider_id="chatgpt", protocol="codex",
                                      base_url="", model=self.settings.codex_model or "По умолчанию в Codex", has_api_key=False,
                                      json_mode=True, builtin=True),
                       ConnectionView(id="ollama", name="Ollama — локально", provider_id="ollama", protocol="ollama",
                                      base_url=f"http://127.0.0.1:{self.settings.ollama_port}", model=self.settings.ollama_model,
                                      has_api_key=False, json_mode=True, builtin=True)]
            if self.settings.llamacpp_port is not None:
                builtin.append(ConnectionView(id="llamacpp", name="llama.cpp — локальная модель", provider_id="llamacpp",
                                              protocol="openai-chat", base_url=f"http://127.0.0.1:{self.settings.llamacpp_port}/v1",
                                              model=self.settings.llamacpp_model, has_api_key=False, json_mode=True, builtin=True))
            profiles = [ConnectionView(id=ident, has_api_key=bool(p["api_key"]), **{k: v for k, v in p.items() if k != "api_key"})
                        for ident, p in self.profiles.items()]
            return ConnectionsView(active_connection_id=self.active, connections=builtin + profiles)

    def save(self, payload: ConnectionInput, ident: str | None = None):
        with self.lock:
            if ident is not None and ident not in self.profiles:
                raise SourceError("not_found", "Подключение не найдено.")
            profile = self._private(payload)
            if ident and payload.api_key is None:
                previous = self.profiles[ident]
                # Never silently forward an old key to a newly entered endpoint/provider.
                if previous["base_url"] != profile["base_url"] or previous["provider_id"] != profile["provider_id"]:
                    if previous["api_key"]:
                        raise SourceError("provider_key_required", "При смене адреса или провайдера введите ключ заново.")
                profile["api_key"] = previous["api_key"]
            ident = ident or str(uuid4())
            profiles = {**self.profiles, ident: profile}
            self._persist(profiles, self.active)
            self.profiles = profiles
            return next(c for c in self.view().connections if c.id == ident)

    def activate(self, ident):
        with self.lock:
            self.engine(ident)
            self._persist(self.profiles, ident)
            self.active = ident
            return self.view()

    def delete(self, ident):
        with self.lock:
            if ident not in self.profiles:
                raise SourceError("not_found", "Подключение не найдено.")
            if ident == self.active:
                raise SourceError("provider_active", "Сначала выберите другое подключение.")
            profiles = {k: v for k, v in self.profiles.items() if k != ident}
            self._persist(profiles, self.active)
            self.profiles = profiles

    def engine(self, ident=None):
        with self.lock:
            ident = ident or self.active
            if ident == "chatgpt":
                return CodexClient(self.settings.codex_binary, self.settings.codex_model)
            if ident == "ollama":
                return OllamaClient(self.settings.ollama_model, self.settings.ollama_port)
            if ident == "llamacpp" and self.settings.llamacpp_port is not None:
                return HTTPModel({"provider_id": "llamacpp", "model": self.settings.llamacpp_model,
                                  "protocol": "openai-chat", "json_mode": True,
                                  "base_url": f"http://127.0.0.1:{self.settings.llamacpp_port}/v1"}, local_schema=True)
            if ident not in self.profiles:
                raise SourceError("not_found", "Подключение не найдено.")
            return HTTPModel(dict(self.profiles[ident]))

    def test(self, ident):
        engine = self.engine(ident)
        # A synthetic passage, never notebook contents. Validates the actual model protocol.
        draft = engine.generate(json.dumps({"question": "Какое слово записано?", "evidence": [
            {"id": "E1", "text": "В заметке записано слово: маяк."}]}, ensure_ascii=False))
        if not draft.claims or any(c.evidence_id != "E1" or c.quote not in "В заметке записано слово: маяк." for c in draft.claims):
            raise SourceError("model_citation_invalid", "Модель ответила, но не вернула проверяемую цитату тестового фрагмента.")
        return {"status": "ok", "model": engine.model}
