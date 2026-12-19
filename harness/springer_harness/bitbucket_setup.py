"""springer bitbucket: connect a Bitbucket Cloud workspace once, test it, or turn it off.

The token is typed at a hidden prompt and goes straight to the OS keychain. It is never
written to a file, an argument, or a log. The daemon reads it at each call, so no restart
is needed.
"""

import getpass
import re
from pathlib import Path

from .common import read_json, write_json
from .providers.bitbucket import API, SECRET_SCOPE, SETTINGS_FILE, TOKEN
from .providers.secrets import KeyringSecrets

STEPS = """Connect Springer to Bitbucket Cloud.

1. Open https://id.atlassian.com/manage-profile/security/api-tokens and choose
   Create API token with scopes, then the Bitbucket app.
2. Give it these scopes:
     read:repository:bitbucket    write:repository:bitbucket
     read:pullrequest:bitbucket   write:pullrequest:bitbucket
     read:pipeline:bitbucket      write:pipeline:bitbucket
     admin:repository:bitbucket   only if Springer creates repositories for new projects
   A workspace access token with the same permissions works too.
3. git itself pushes with your own SSH key or credential helper, not this token.
"""


def load_settings(home):
    found = read_json(Path(home) / SETTINGS_FILE)
    return found if isinstance(found, dict) and found.get("workspace") else None


def verify(workspace, token, transport=None):
    """Why the token cannot read the workspace's repositories, or None."""
    import httpx
    try:
        with httpx.Client(timeout=30, transport=transport) as client:
            response = client.get(f"{API}/repositories/{workspace}", params={"pagelen": 1},
                                  headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        return f"Bitbucket could not be reached ({type(exc).__name__})"
    return {200: None, 401: "Bitbucket refused the token", 403: "the token lacks read:repository:bitbucket",
            404: f"there is no workspace {workspace}, or the token cannot see it"}.get(
                response.status_code, f"Bitbucket answered {response.status_code}")


def setup(home, secrets=None, ask=input, ask_secret=getpass.getpass, check=verify):
    secrets = secrets or KeyringSecrets()
    current = load_settings(home) or {}
    print(STEPS)

    def asked(question, default):
        return ask(f"{question} [{default}]: " if default else f"{question}: ").strip() or default

    workspace = asked("Workspace ID, as in bitbucket.org/<workspace>", current.get("workspace", ""))
    if not re.fullmatch(r"[\w.-]+", workspace):
        print("Not saved: a workspace ID is letters, digits, dots, hyphens, and underscores.")
        return 1
    project_key = asked("Project key for new repositories (optional)", current.get("project_key", ""))
    protocol = asked("git over ssh or https, for new repositories", current.get("protocol", "ssh")).lower()
    if protocol not in ("ssh", "https"):
        print("Not saved: choose ssh or https.")
        return 1
    token = ask_secret("Token (hidden): ").strip()
    problem = check(workspace, token) if token else "nothing was typed"
    if problem:
        print(f"Not saved: {problem}.")
        return 1
    secrets.set(SECRET_SCOPE, TOKEN, token)
    write_json(Path(home) / SETTINGS_FILE, {"workspace": workspace, "project_key": project_key, "protocol": protocol})
    print(f"Connected to {workspace}. Switch a project to it in the Projects pane with e, source host "
          "Bitbucket pull requests.")
    return 0


def test(home, secrets=None, check=verify):
    settings = load_settings(home)
    token = (secrets or KeyringSecrets()).get(SECRET_SCOPE, TOKEN)
    if settings is None or not token:
        print("Bitbucket is not set up. Run: springer bitbucket setup")
        return 1
    problem = check(settings["workspace"], token)
    print(f"Bitbucket: {problem}." if problem else f"The token reads {settings['workspace']}.")
    return 1 if problem else 0


def off(home, secrets=None):
    (Path(home) / SETTINGS_FILE).unlink(missing_ok=True)
    (secrets or KeyringSecrets()).delete(SECRET_SCOPE, TOKEN)
    print("Bitbucket is off and the token is removed from the keychain. Revoke it in your Atlassian account too.")
    return 0


def bitbucket(home, action):
    return {"setup": setup, "test": test, "off": off}[action](home)
