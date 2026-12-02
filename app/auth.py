from collections import deque
from hashlib import scrypt
from hmac import compare_digest
from secrets import token_urlsafe
from threading import Lock
from time import monotonic


SESSION_COOKIE = "__Host-ozon-editor"
SESSION_LIFETIME = 12 * 60 * 60
ATTEMPT_WINDOW = 60


def password_digest(password: str, salt: bytes) -> bytes:
    return scrypt(password.encode(), salt=salt, n=32768, r=8, p=3, maxmem=64 * 1024 * 1024)


class LoginSessions:
    def __init__(self, username: str, verifier: str):
        salt, _, digest = verifier.partition(":")
        self.salt = bytes.fromhex(salt)
        self.digest = bytes.fromhex(digest)
        if not username or len(self.salt) != 16 or len(self.digest) != 64:
            raise ValueError("Configure both the Ozon Editor login and a valid password verifier.")
        self.username = username.encode()
        self.lock = Lock()
        self.sessions: dict[str, float] = {}
        self.attempts: deque[tuple[float, str]] = deque()

    def allow_attempt(self, address: str) -> bool:
        now = monotonic()
        with self.lock:
            while self.attempts and self.attempts[0][0] <= now - ATTEMPT_WINDOW:
                self.attempts.popleft()
            if len(self.attempts) >= 30 or sum(ip == address for _, ip in self.attempts) >= 5:
                return False
            self.attempts.append((now, address))
            return True

    def verify(self, username: str, password: str) -> bool:
        username_ok = compare_digest(username.encode(), self.username)
        password_ok = compare_digest(password_digest(password, self.salt), self.digest)
        return username_ok and password_ok

    def start(self) -> str:
        token = token_urlsafe(32)
        now = monotonic()
        with self.lock:
            self.sessions = {key: expires for key, expires in self.sessions.items() if expires > now}
            self.sessions[token] = now + SESSION_LIFETIME
        return token

    def valid(self, token: str) -> bool:
        with self.lock:
            return self.sessions.get(token, 0) > monotonic()

    def end(self, token: str) -> None:
        with self.lock:
            self.sessions.pop(token, None)
