"""Send a single test prompt to the Gemini API."""

from pathlib import Path
import sys

from dotenv import dotenv_values
from google import genai
from google.genai import errors, types


MODEL_NAME = "gemini-3.5-flash-lite"
PROMPT = "Reply with exactly: Gemini connection successful."
ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def main() -> int:
    api_key = (dotenv_values(ENV_FILE).get("GEMINI_API_KEY") or "").strip()
    if not api_key:
        print("GEMINI_API_KEY is missing from the root .env file.", file=sys.stderr)
        return 1

    try:
        with genai.Client(
            api_key=api_key,
            vertexai=False,
            http_options=types.HttpOptions(timeout=30_000),
        ) as client:
            response = client.models.generate_content(model=MODEL_NAME, contents=PROMPT)
            response_text = response.text
    except errors.APIError as error:
        print(f"Gemini API request failed (HTTP {error.code}).", file=sys.stderr)
        return 1
    except Exception:
        # SDK and transport errors may contain request details.
        print("Could not complete the Gemini API connection test.", file=sys.stderr)
        return 1

    if not response_text:
        print("Gemini returned no text.", file=sys.stderr)
        return 1

    print(response_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
