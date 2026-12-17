from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)

_MIME_BY_SUFFIX = {
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
}


@dataclass(frozen=True)
class GeminiConfig:
    api_key: str
    embed_model: str
    fast_model: str
    chat_model: str

    @classmethod
    def from_env(cls) -> GeminiConfig:
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError("Missing required environment variable: GEMINI_API_KEY")
        return cls(
            api_key=api_key,
            embed_model=os.getenv("GEMINI_EMBED_MODEL", "gemini-embedding-2"),
            fast_model=os.getenv("GEMINI_FAST_MODEL", "gemini-3.5-flash-lite"),
            chat_model=os.getenv("GEMINI_CHAT_MODEL", "gemini-3.8-flash"),
        )


class GeminiBrainClient:
    """Thin wrapper around google-genai for embeddings, transcription, structured extraction, and chat."""

    def __init__(self, config: GeminiConfig | None = None) -> None:
        self.config = config or GeminiConfig.from_env()
        self._client = genai.Client(api_key=self.config.api_key)

    def embed_text(
        self,
        text: str,
        *,
        mode: Literal["query", "document"] = "document",
    ) -> list[float]:
        """Generate a 768-dim embedding for a single string using gemini-embedding-2."""
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            cleaned = "(vacío)"

        if mode == "query":
            prompt = f"task: search result | query: {cleaned}"
        else:
            prompt = f"title: none | text: {cleaned}"

        response = self._client.models.embed_content(
            model=self.config.embed_model,
            contents=prompt,
            config=types.EmbedContentConfig(output_dimensionality=768),
        )
        if not response.embeddings:
            raise RuntimeError("Gemini embed_content returned no embeddings")
        values = response.embeddings[0].values
        if not values:
            raise RuntimeError("Gemini embed_content returned empty vector")
        return list(values)

    def transcribe_audio(self, audio_path: Path) -> str:
        """Transcribe voice note preserving Rioplatense Spanish, idioms, and filler words."""
        mime_type = _MIME_BY_SUFFIX.get(audio_path.suffix.lower(), "audio/ogg")
        audio_bytes = audio_path.read_bytes()

        instruction = (
            "Transcribí este audio literalmente en español rioplatense. "
            "Mantené el voseo, modismos, lunfardo, muletillas y tono natural del hablante. "
            "NO neutralices ni formalices las expresiones. "
            "Devolvé únicamente el texto transcripto, sin comentarios ni encabezados."
        )

        response = self._client.models.generate_content(
            model=self.config.fast_model,
            contents=[
                types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                instruction,
            ],
            config=types.GenerateContentConfig(temperature=0.0),
        )
        return (response.text or "").strip()

    def generate_structured(
        self,
        prompt: str,
        schema: type[T],
        *,
        system_instruction: str | None = None,
    ) -> T:
        """Generate a Pydantic-validated structured output using the fast model."""
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema,
            system_instruction=system_instruction,
            temperature=0.1,
        )
        response = self._client.models.generate_content(
            model=self.config.fast_model,
            contents=prompt,
            config=config,
        )
        if getattr(response, "parsed", None) is not None:
            parsed = response.parsed
            if isinstance(parsed, schema):
                return parsed
            return schema.model_validate(parsed)
        if not response.text:
            raise RuntimeError("Gemini structured output returned empty text")
        return schema.model_validate_json(response.text)

    def generate_chat(
        self,
        prompt: str,
        *,
        system_instruction: str,
    ) -> str:
        """Generate conversational response using the chat model."""
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.4,
        )
        response = self._client.models.generate_content(
            model=self.config.chat_model,
            contents=prompt,
            config=config,
        )
        return (response.text or "").strip()
