"""Transactional email over HTTPS, suitable for the hosted API."""
import os

import httpx
from fastapi import HTTPException


def send_verification_code(email: str, code: str):
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    sender = os.getenv("EMAIL_FROM", "").strip()
    if not api_key or not sender:
        raise HTTPException(503, "Email verification is not configured on the server.")
    try:
        response = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "from": sender, "to": [email],
                "subject": "Your NextChapter verification code",
                "text": f"Your NextChapter verification code is {code}.\n\n"
                        "It expires in 10 minutes. Enter it only on the NextChapter registration page "
                        "where you requested it. Do not share this code.\n\n"
                        "If you did not request this, you can ignore this email.",
            },
            timeout=15,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        # Never return provider responses: they may contain addresses or credentials.
        raise HTTPException(503, "Could not send the verification email. Please try again later.") from exc
