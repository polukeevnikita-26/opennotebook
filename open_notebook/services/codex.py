"""Subscription-backed text generation through the user's authenticated Codex CLI."""
import json
import os
import shutil
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from open_notebook.services.rag import Draft, GroundedDraft, _RESPONSE_BYTES, system_prompt
from open_notebook.sources.base import SourceError


class CodexClient:
    # Conservative UTF-8 prompt budget; models with unknown context sizes keep
    # the smaller legacy retrieval path rather than assuming a large window.
    full_context_bytes = 64000

    def __init__(self, binary: str = "codex", model: str | None = None, timeout: float = 120):
        self.binary = binary
        self.selected_model = model
        self.model = f"codex/{model}" if model else "codex"
        self.timeout = timeout

    def generate(self, prompt: str, *, schema: type[Draft] = GroundedDraft) -> Draft:
        binary = shutil.which(self.binary)
        if binary is None:
            raise SourceError("codex_unavailable", "Codex CLI was not found. Install Codex and run codex login with ChatGPT.")
        with TemporaryDirectory(prefix="open-notebook-codex-") as temporary:
            root = Path(temporary)
            schema_path, output = root / "schema.json", root / "answer.json"
            schema_path.write_text(json.dumps(schema.model_json_schema()), encoding="utf-8")
            args = [
                binary, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "read-only", "--color", "never",
                "--output-schema", str(schema_path), "--output-last-message", str(output),
                "-c", 'forced_login_method="chatgpt"', "-c", "project_doc_max_bytes=0",
                "-c", 'web_search="disabled"', "-c", "agents.enabled=false",
            ]
            # This invocation answers from supplied excerpts; it does not operate the computer.
            for feature in (
                "shell_tool", "apps", "plugins", "hooks", "multi_agent", "browser_use",
                "computer_use", "in_app_browser", "image_generation", "view_image", "skill_search",
            ):
                args.extend(("--disable", feature))
            if self.selected_model:
                args.extend(("--model", self.selected_model))
            args.append("-")
            # Use saved ChatGPT authentication, without falling back to billable API keys.
            env = {key: value for key, value in os.environ.items()
                   if key not in {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"}}
            instructions = (
                system_prompt(schema) + "\nReturn only the JSON matching the supplied schema. "
                "Do not use tools, read files, or perform any other actions.\n\n" + prompt
            )
            with (root / "stderr.log").open("w+b") as errors:
                try:
                    with subprocess.Popen(
                        args, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=errors, start_new_session=True,
                    ) as process:
                        try:
                            process.communicate(instructions.encode("utf-8"), timeout=self.timeout)
                        except BaseException:
                            # Terminate the whole invocation before deleting its temporary files.
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            process.wait()
                            raise
                except subprocess.TimeoutExpired as exc:
                    raise SourceError("model_timeout", "Codex exceeded the answer time limit.") from exc
                except OSError as exc:
                    raise SourceError("codex_unavailable", "Codex CLI could not start. Check OPEN_NOTEBOOK_CODEX_BIN.") from exc
                if process.returncode:
                    errors.seek(max(0, errors.tell() - 8000))
                    diagnostic = errors.read().decode("utf-8", errors="replace").casefold()
                    if any(value in diagnostic for value in ("not logged in", "unauthorized", "401", "please log in", "not authenticated")):
                        raise SourceError("codex_unavailable", "Codex ChatGPT authentication is unavailable. Run codex login.")
                    raise SourceError("model_request_failed", "Codex could not generate the answer.",
                                      {"exit_code": process.returncode})
            try:
                if output.stat().st_size > _RESPONSE_BYTES:
                    raise SourceError("model_output_invalid", "The Codex response exceeds the size limit.")
                return schema.model_validate_json(output.read_bytes())
            except (OSError, ValueError) as exc:
                raise SourceError("model_output_invalid", "Codex did not return valid structured claims.") from exc
