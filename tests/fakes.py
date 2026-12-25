"""Stand-ins both agents' tests use: the session store and the token check."""

from common.token_verifier import InvalidTokenError


class FakeStore:
    """The SessionStore Protocol in memory. Can fail on load or save, records every save."""

    def __init__(self, turns=None, load_error=None, save_error=None):
        self.turns = {key: list(value) for key, value in (turns or {}).items()}
        self.load_error, self.save_error = load_error, save_error
        self.loads, self.saves = [], []

    def load(self, user_id, session_id):
        self.loads.append((user_id, session_id))
        if self.load_error:
            raise self.load_error
        messages = []
        for question, answer_text in self.turns.get((user_id, session_id), []):
            messages += [
                {"role": "user", "content": question},
                {"role": "assistant", "content": answer_text},
            ]
        return messages

    def save_turn(self, user_id, session_id, question, answer_text):
        if self.save_error:
            raise self.save_error
        self.saves.append((user_id, session_id, question, answer_text))
        self.turns.setdefault((user_id, session_id), []).append((question, answer_text))


class FakeVerifier:
    """Accepts "Bearer <name>" and returns sub-<name>, like a verified token's `sub`."""

    def verify(self, authorization):
        scheme, _, token = (authorization or "").partition(" ")
        if scheme != "Bearer" or not token or token == "forged":  # noqa: S105 - a test name
            raise InvalidTokenError("rejected")
        return f"sub-{token}"
