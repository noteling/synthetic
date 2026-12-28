"""A made-up submit hook for a Desk settings tab: which sites an employee may use.

Reads {"v", "tab", "home", "file", "owner", "old", "new"} on stdin and prints one answer:
{"result": "accept"}, {"result": "accept", "value": <the file to save instead>} or {"result": "reject", "message": ...}.
"""
import json
import sys
from urllib.parse import urlsplit

COMPANY = ".example.test"


def host(text):
    text = text.strip()
    return urlsplit(text if "//" in text else "//" + text).hostname or ""


def check(new):
    seen = set()
    for row in new.get("sites", []):
        name = host(row["site"])
        if not name:
            return dict(result="reject", message="Every row needs a site, for example wiki%s." % COMPANY)
        if not name.endswith(COMPANY):
            return dict(result="reject", message="%s doesn't use the company sign-in, so it can't be added." % name)
        if name in seen:
            return dict(result="reject", message="%s is listed twice." % name)
        seen.add(name)
        row["site"] = name
        row.setdefault("access", "read")
    return dict(result="accept", value=new)


if __name__ == "__main__":
    print(json.dumps(check(json.load(sys.stdin)["new"])))
