import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv(override=True)

@dataclass
class Provider:
    name: str
    base_url: str
    api_key: str
    model: str

def _key(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing {name}. Add it to your .env file.")
    return value

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai"

PROVIDERS = [
    Provider("groq", "https://api.groq.com/openai/v1",
             _key("GROQ_API_KEY"), os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")),
    Provider("gemini", GEMINI_URL,
             _key("GEMINI_API_KEY"), os.getenv("GEMINI_MODEL", "gemini-flash-latest")),
    Provider("gemini-lite", GEMINI_URL,
             _key("GEMINI_API_KEY"), os.getenv("GEMINI_FALLBACK_MODEL", "gemini-flash-lite-latest")),
]