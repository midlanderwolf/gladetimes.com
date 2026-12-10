import requests
from django.conf import settings

AUTHORIZE_URL = "https://discord.com/api/oauth2/authorize"
TOKEN_URL = "https://discord.com/api/oauth2/token"
USER_URL = "https://discord.com/api/users/@me"


def get_authorize_url(redirect_uri, state):
    params = {
        "client_id": settings.DISCORD_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "identify email",
        "state": state,
        "prompt": "none",
    }
    query = "&".join(f"{key}={value}" for key, value in params.items())
    return f"{AUTHORIZE_URL}?{query}"


def exchange_code(code, redirect_uri):
    response = requests.post(
        TOKEN_URL,
        data={
            "client_id": settings.DISCORD_CLIENT_ID,
            "client_secret": settings.DISCORD_CLIENT_SECRET,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def get_user(access_token):
    response = requests.get(
        USER_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()


def get_approved_ids():
    try:
        lines = settings.APPROVED_DISCORD_IDS_FILE.read_text().splitlines()
    except FileNotFoundError:
        return set()

    ids = set()
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if line:
            ids.add(line)
    return ids


def is_approved(discord_id):
    return discord_id in get_approved_ids()
