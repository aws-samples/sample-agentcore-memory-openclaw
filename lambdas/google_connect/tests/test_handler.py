import time

from botocore.exceptions import ClientError

import handler

CODE = "a" * 32


class Table:
    def __init__(self, item=None):
        self.items = {item["pk"]: item} if item else {}

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(Key["pk"])
        return {"Item": dict(item)} if item else {}

    def update_item(self, Key, ConditionExpression, UpdateExpression, **_):
        field = UpdateExpression.split()[1]
        item = self.items.get(Key["pk"])
        if not item or item.get(field):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        item[field] = True


class Identity:
    def __init__(self):
        self.completed = []

    def complete_resource_token_auth(self, userIdentifier, sessionUri):
        self.completed.append((userIdentifier, sessionUri))


def _item(**kw):
    return {"pk": f"connect#{CODE}", "user_id": "owner", "session_uri": "urn:s1",
            "auth_url": "https://accounts.google.com/x", "expires_at": int(time.time()) + 600, **kw}


def _ev(path, params, cookies=None):
    return {"rawPath": path, "queryStringParameters": params, "cookies": cookies or [],
            "requestContext": {"http": {"method": "GET"}}}


def test_full_flow_binds_the_session_to_the_browser():
    table, identity = Table(_item()), Identity()
    start = handler.handle(_ev("/start", {"n": CODE}), table, identity)
    assert start["statusCode"] == 302 and start["headers"]["Location"] == "https://accounts.google.com/x"
    cookie = start["cookies"][0].split(";")[0]
    assert "HttpOnly" in start["cookies"][0] and "Secure" in start["cookies"][0]
    done = handler.handle(_ev("/callback", {"session_id": "urn:s1"}, [cookie]), table, identity)
    assert done["statusCode"] == 200 and identity.completed == [({"userId": "owner"}, "urn:s1")]
    # Spent: neither step works again.
    assert handler.handle(_ev("/callback", {"session_id": "urn:s1"}, [cookie]), table, identity)["statusCode"] == 410
    assert handler.handle(_ev("/start", {"n": CODE}), table, identity)["statusCode"] == 410


def test_link_opens_once():
    table, identity = Table(_item()), Identity()
    assert handler.handle(_ev("/start", {"n": CODE}), table, identity)["statusCode"] == 302
    again = handler.handle(_ev("/start", {"n": CODE}), table, identity)
    assert again["statusCode"] == 410 and "works once" in again["body"]


def test_callback_without_the_cookie_or_for_another_session_is_refused():
    table, identity = Table(_item()), Identity()
    assert handler.handle(_ev("/callback", {"session_id": "urn:s1"}), table, identity)["statusCode"] == 410
    wrong = handler.handle(_ev("/callback", {"session_id": "urn:other"}, [f"gp_connect={CODE}"]), table, identity)
    assert wrong["statusCode"] == 400 and identity.completed == []


def test_expired_or_malformed_codes():
    table, identity = Table(_item(expires_at=int(time.time()) - 1)), Identity()
    assert handler.handle(_ev("/start", {"n": CODE}), table, identity)["statusCode"] == 410
    assert handler.handle(_ev("/start", {"n": "../x"}), table, identity)["statusCode"] == 410
    assert handler.handle(_ev("/other", {}), table, identity)["statusCode"] == 404
