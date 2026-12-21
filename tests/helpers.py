from fastapi.testclient import TestClient

from qcapp.db import User
from qcapp.security import hash_password
from qcapp.web.app import create_app

PW = "Test-password-1"


def make_user(Session, username="admin", role="admin", full_name="Ada Admin", credentials=None):
    with Session() as db:
        if not db.query(User).filter_by(username=username).first():
            db.add(User(username=username, role=role, full_name=full_name, credentials=credentials,
                        password_hash=hash_password(PW)))
            db.commit()


def client(env, username="admin", role="admin", **kw):
    cfg, Session, pipe = env
    make_user(Session, username, role, **kw)
    c = TestClient(create_app(cfg, Session, pipe))
    r = c.post("/login", data={"username": username, "password": PW}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return c


def login(c, username):
    c.get("/logout")
    r = c.post("/login", data={"username": username, "password": PW}, follow_redirects=False)
    assert r.status_code == 303, r.text
