"""Manual Resend SDK smoke test.

This is a developer utility, not part of the automated test suite. Credentials
are read from the environment so no secret is stored in the repository, and the
script is a no-op unless both ``RESEND_API_KEY`` and ``RESEND_TEST_TO`` are set.
It therefore never exposes or requires real credentials to run.
"""

import os
import sys

import resend

DEFAULT_FROM = "TourPie <noreply@send.tourpie.com>"


def main() -> int:
    api_key = os.getenv("RESEND_API_KEY")
    recipient = os.getenv("RESEND_TEST_TO")

    if not api_key or not recipient:
        print(
            "Skipping Resend smoke test: set RESEND_API_KEY and RESEND_TEST_TO to run."
        )
        return 0

    resend.api_key = api_key

    try:
        response = resend.Emails.send(
            {
                "from": os.getenv("RESEND_TEST_FROM", DEFAULT_FROM),
                "to": [recipient],
                "subject": "SDK Test",
                "html": "<strong>Hello from Resend SDK</strong>",
            }
        )
    except Exception as exc:
        # Report the error type only; never surface the API key.
        print(f"Resend smoke test failed: {type(exc).__name__}")
        return 1

    message_id = response.get("id") if isinstance(response, dict) else None
    print(f"Resend smoke test sent: id={message_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
