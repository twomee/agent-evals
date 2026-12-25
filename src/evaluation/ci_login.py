"""Sign in as the CI test customer, for an eval that no person starts.

The login is a secret that AWS generated (infra/github-access.template.yaml), and only the eval
role can read it. The token stays inside this process: it never becomes an environment variable,
a step output or a log line.
"""

import json

# The secret's fixed name. Its ARN is an output of the access stack, which the eval role can't read.
SECRET_NAME = "{stack}-github-ci-user"  # noqa: S105 - a name, not a password


class SignInError(RuntimeError):
    """Cognito answered, but not with a token."""


def sign_in(secrets, cognito, stack: str, client_id: str) -> str:
    """Return an access token for the CI test customer."""
    secret = secrets.get_secret_value(SecretId=SECRET_NAME.format(stack=stack))
    login = json.loads(secret["SecretString"])
    response = cognito.initiate_auth(
        ClientId=client_id,
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": login["username"], "PASSWORD": login["password"]},
    )
    if "AuthenticationResult" not in response:
        raise SignInError(f"sign-in stopped at {response.get('ChallengeName')}")
    return response["AuthenticationResult"]["AccessToken"]
