# License AGPL-3.0-or-later
"""Allow only the Contact Center contracts enabled for this lab session.

The relay owns credentials, media bounds and the one-use message ID reservation.
All transport callbacks come from the authenticated relay.
"""

import base64
import re
import time
from urllib.parse import quote, unquote, urlsplit

PHONE = r"[1-9][0-9]{7,14}"
USER = r"[0-9]{1,32}@(?:c\.us|lid)"
GROUP = r"[0-9]{1,32}(?:-[0-9]{1,20})?@g\.us"
CHAT = f"(?:{USER}|{GROUP})"
NATIVE = r"[a-zA-Z0-9_.:-]{1,200}"
RESERVED = {"/api/sendText", "/api/sendPoll", "/api/sendLocation", "/api/sendContactVcard"}
PREVIEW = "/api/send/link-custom-preview"
REACTIONS = ("", "👍", "❤️", "😂", "😮", "😢", "🙏", "👏", "🎉", "🔥", "👎", "😍", "✅")


def require(ok):
    if not ok:
        raise PermissionError()


def enabled(route, feature):
    flags = route.get("features")
    require(isinstance(flags, list) and feature in flags)


def shape(value, keys, optional=""):
    require(isinstance(value, dict) and set(keys.split()) <= value.keys() <= set((keys + " " + optional).split()))


def match(value, pattern):
    require(isinstance(value, str) and re.fullmatch(pattern, value))
    return value


def line(value, maximum=255, empty=False):
    require(isinstance(value, str) and (empty or value.strip()) and len(value) <= maximum
            and not re.search(r"[\x00-\x1f\x7f]", value))
    return value


def text(value):
    require(isinstance(value, str) and value.strip() and len(value) <= 8000)


def one(items):
    require(isinstance(items, list) and len(items) == 1)
    return items[0]


def native(value):
    require(match(value, NATIVE) not in (".", ".."))


def target(value, chat=None, direction=None):
    side, peer, key = value.split("_", 2)
    require(side in ("true", "false") and (not direction or direction == side))
    match(peer, CHAT)
    require(not chat or chat == peer)
    author = None
    if peer.endswith("@g.us"):
        key, author = key.rsplit("_", 1)
        match(author, USER)
    native(key)
    return author


def choices(rows, minimum):
    require(isinstance(rows, list) and minimum <= len(rows) <= 12)
    require(len({line(row, 100) for row in rows}) == len(rows))


def media(route, path, data):
    """Keep the relay's MIME, byte and reservation checks in force for every file."""
    keys = "session chatId id file"
    if path in ("/api/sendVideo", "/api/sendSticker"):
        enabled(route, "media_extra")
    if path == "/api/sendVideo":
        shape(data, keys + " caption", "reply_to convert asNote")
        require(type(data.get("asNote", False)) is bool)
        require(not data.get("asNote") or not (data["caption"] or data.get("convert")))
    elif path == "/api/sendSticker":
        shape(data, keys, "reply_to")
    elif path == "/api/sendVoice":
        shape(data, keys, "reply_to convert")
    else:
        require(path in ("/api/sendImage", "/api/sendFile"))
        shape(data, keys + " caption", "reply_to")
    require(type(data.get("convert", False)) is bool)


def _reserved(route, path, data):
    """Called inside send() before consuming the reservation, including mentions."""
    keys = "session chatId id "
    if path == "/api/sendText":
        shape(data, keys + "text", "linkPreview reply_to mentions")
        text(data["text"])
        require(data.get("linkPreview", False) is False)
        result = dict(text=data["text"], linkPreview=False)
        if "mentions" in data:
            enabled(route, "mentions")
            people = data["mentions"]
            require(data["chatId"].endswith("@g.us") and isinstance(people, list) and 1 <= len(people) <= 32)
            tags = set(re.findall(r"(?<!\S)@[\w-]+", data["text"]))
            for person in people:
                match(person, PHONE + r"@c\.us")
                require("@" + person[:-5] in tags)
            require(len(set(people)) == len(people))
            result["mentions"] = people
        return result

    enabled(route, "interactive")
    if path == "/api/sendPoll":
        shape(data, keys + "poll", "reply_to")
        poll = data["poll"]
        shape(poll, "name options multipleAnswers")
        line(poll["name"])
        choices(poll["options"], 2)
        require(type(poll["multipleAnswers"]) is bool)
        return dict(poll=poll)
    if path == "/api/sendLocation":
        shape(data, keys + "title latitude longitude", "reply_to")
        line(data["title"])
        for field, limit in (("latitude", 90), ("longitude", 180)):
            require(type(data[field]) in (float, int) and -limit <= data[field] <= limit)
        return {k: data[k] for k in ("title", "latitude", "longitude")}
    require(path == "/api/sendContactVcard")
    shape(data, keys + "contacts", "reply_to")
    entry = one(data["contacts"])
    shape(entry, "fullName phoneNumber whatsappId")
    require(not re.search(r"[\\;,]", line(entry["fullName"])))
    require(entry["phoneNumber"] == "+" + match(entry["whatsappId"], PHONE))
    return dict(contacts=[entry])


def reserved(route, path, data):
    try:
        return _reserved(route, path, data)
    except (TypeError, KeyError, ValueError, AttributeError):
        raise PermissionError() from None


def interactive(path, data, chat):
    if path == "/api/sendPollVote":
        shape(data, "session chatId pollMessageId votes")
        native(data["pollMessageId"])
        choices(data["votes"], 0)
    elif path == "/api/sendList":
        shape(data, "session chatId message")
        match(chat, USER)
        msg = data["message"]
        shape(msg, "title description button sections")
        line(msg["title"], 60)
        line(msg["description"], 1024)
        section = one(msg["sections"])
        shape(section, "title rows")
        require(section["title"] == msg["title"] and msg["button"] == "Escolher")
        rows = section["rows"]
        require(isinstance(rows, list) and 1 <= len(rows) <= 10)
        for i, row in enumerate(rows, 1):
            shape(row, "title rowId")
            require(row["rowId"] == str(i))
            line(row["title"], 24)
        require(len({r["title"] for r in rows}) == len(rows))
    elif path == PREVIEW:
        shape(data, "session chatId text preview")
        preview = data["preview"]
        shape(preview, "url title description image")
        url = line(preview["url"], 2048)
        text(data["text"])
        parsed = urlsplit(url)
        require(url in data["text"].split() and len(re.findall("https?://", data["text"], re.I)) == 1
                and parsed.scheme == "https" and parsed.hostname
                and "." in parsed.hostname and parsed.username is None and not re.search(r"[\\\s]", url))
        line(preview["title"])
        line(preview["description"], 1024, empty=True)
        image = preview["image"]
        shape(image, "filename mimetype data")
        require(image["filename"] == "preview.jpg" and image["mimetype"] == "image/jpeg")
        raw = base64.b64decode(image["data"], validate=True)
        require(raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9") and len(raw) <= 256 * 1024)
    else:
        shape(data, "chatId event")
        event = data["event"]
        shape(event, "name description startTime", "endTime location")
        line(event["name"], 100)
        line(event["description"], 1024, empty=True)
        start = event["startTime"]
        require(type(start) is int and time.time() < start < 253402300800)
        if "endTime" in event:
            end = event["endTime"]
            require(type(end) is int and start < end < 253402300800)
        if "location" in event:
            shape(event["location"], "name")
            line(event["location"]["name"])


def group_change(method, path, data):
    if method == "PUT" and path in ("subject", "description"):
        shape(data, path)
        line(data[path], 100 if path == "subject" else 2048)
        return "updated"
    require(method == "POST" and path in (
        "create", "participants/add", "participants/remove", "admin/promote", "admin/demote"
    ))
    if path == "create":
        shape(data, "name participants")
        line(data["name"], 100)
    else:
        shape(data, "participants")
    member = one(data["participants"])
    shape(member, "id")
    match(member["id"], PHONE + r"@c\.us" if path in ("create", "participants/add") else USER)
    return "created" if path == "create" else "member"


def allow(name, route, method, path, data):
    """Return the response projection for one exact method, path and body."""
    prefix = "/api/" + match(name, r"[A-Za-z0-9_-]{1,96}")
    require(path.startswith("/api/") and not re.search(r"[\x00-\x20\x7f#\\]", path))
    if method == "GET":
        require(data is None)
        if re.fullmatch(rf"/api/contacts/profile-picture\?contactId={USER.replace('@', '%40')}&session={name}", path):
            enabled(route, "photos")
            return "contact"
    elif method in ("POST", "PUT", "DELETE"):
        require(route.get("send") is True and (data is None if method == "DELETE" else isinstance(data, dict)))
        if method == "POST" and path in RESERVED:
            require(data["session"] == name)
            return "reserved"
        if method == "POST" and path in ("/api/sendPollVote", "/api/sendList", PREVIEW, prefix + "/events"):
            enabled(route, "interactive")
            require(path == prefix + "/events" or data["session"] == name)
            interactive(path, data, match(data["chatId"], CHAT))
            return "message"
        if method == "POST" and path == "/api/sendSeen":
            enabled(route, "seen")
            shape(data, "session chatId messageIds type", "participant")
            require(data["session"] == name and data["type"] == "read")
            author = target(one(data["messageIds"]), match(data["chatId"], CHAT), "false")
            require(author == data.get("participant") and ("participant" in data) == bool(author))
            return "status"
        if method == "PUT" and path == "/api/reaction":
            enabled(route, "actions")
            shape(data, "session messageId reaction")
            require(data["session"] == name and data["reaction"] in REACTIONS)
            target(data["messageId"])
            return "message"
    else:
        raise PermissionError()

    if method == "GET" and (path in ("/api/sessions/" + name, prefix + "/new-message-id")
            or re.fullmatch(rf"/api/contacts/check-exists\?phone={PHONE}&session={name}", path)
            or re.fullmatch(prefix + "/lids/pn/" + PHONE, path)
            or re.fullmatch(prefix + r"/groups\?exclude=participants&sortBy=id&sortOrder=asc&limit=100&offset=[0-9]+", path)
            or re.fullmatch(prefix + r"/chats/all/messages\?filter\.timestamp\.gte=[0-9]+&filter\.timestamp\.lte=[0-9]+&sortOrder=asc&limit=[0-9]+&downloadMedia=false&merge=true", path)):
        return "query"

    require(path.startswith(prefix + "/"))
    tail = path[len(prefix) + 1:]
    if method == "GET" and tail.endswith("?downloadMedia=true"):
        # One direct message. An outbound document requires a verified metadata GET first.
        resource = tail.removesuffix("?downloadMedia=true")
        decoded = unquote(resource)
        require(quote(decoded, safe="/") == resource)
        msg = re.fullmatch(rf"chats/({USER})/messages/(false|true)_\1_[A-Za-z0-9_-]{{1,200}}", decoded)
        require(msg and msg[1] not in (route.get("owner"), route.get("lid")))
        if msg[2] == "true":
            require(route.get("send") is True)
            return "own_document"
        return "history_media"
    if method == "GET" and tail.endswith("?downloadMedia=false"):
        tail = tail.removesuffix("?downloadMedia=false")
        require(tail.startswith("chats/"))
    decoded = unquote(tail)
    require(quote(decoded, safe="/") == tail)
    msg = re.fullmatch(rf"chats/({CHAT})/messages/(.+)", decoded)
    if msg and method == "GET":
        native(msg[2])
        return "query"
    if msg and method in ("PUT", "DELETE"):
        enabled(route, "actions")
        target(msg[2], msg[1], "true")
        if method == "PUT":
            shape(data, "text linkPreview")
            text(data["text"])
            require(data["linkPreview"] is False)
        return "message"

    if method == "GET" and re.fullmatch("groups/" + GROUP, decoded):
        enabled(route, "group_admin")
        return "group"
    group = re.fullmatch(rf"groups/{GROUP}/(.+)", decoded)
    if group and method == "GET":
        if group[1] == "participants/v2":
            enabled(route, "participants")
            return "participants"
        require(group[1] == "picture")
        enabled(route, "photos")
        return "picture"
    if method != "GET" and (decoded == "groups" or group):
        enabled(route, "group_admin")
        require(not group or group[1] != "create")
        return group_change(method, group[1] if group else "create", data)
    if method == "GET" and re.fullmatch("presence/" + USER, decoded):
        enabled(route, "presence")
        return "presence"
    if method == "POST" and decoded == "presence":
        enabled(route, "signal")
        shape(data, "chatId presence")
        match(data["chatId"], CHAT)
        require(data["presence"] in ("typing", "recording", "paused"))
        return "status"
    chat_labels = re.fullmatch("labels/chats/" + CHAT, decoded)
    if method == "GET" and (decoded == "labels" or chat_labels):
        enabled(route, "labels")
        return "labels"
    if method == "PUT" and chat_labels:
        enabled(route, "labels")
        enabled(route, "labels_add")
        shape(data, "labels")
        require(isinstance(data["labels"], list) and 1 <= len(data["labels"]) <= 256)
        for item in data["labels"]:
            shape(item, "id")
            match(item["id"], "[0-9]{1,32}")
        require(len({r["id"] for r in data["labels"]}) == len(data["labels"]))
        return "add"
    raise PermissionError()


def photo(url, fetch):
    """The isolated client cannot fetch the image. Forward bytes without credentials."""
    if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f]", url):
        return False
    limit = 1024 * 1024
    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != "pps.whatsapp.net":
            return False
        with fetch(url, stream=True, timeout=(3, 5), allow_redirects=False,
                   headers={"Accept-Encoding": "identity"}) as response:
            if (response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity"
                    or not 0 <= int(response.headers.get("Content-Length", 0)) <= limit):
                return False
            raw = bytearray()
            for chunk in response.iter_content(65536):
                if len(raw) + len(chunk) > limit:
                    return False
                raw.extend(chunk)
        jpeg = raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9")
        png = raw.startswith(b"\x89PNG\r\n\x1a\n") and raw.endswith(b"IEND\xaeB\x60\x82")
        if jpeg or png:
            return base64.b64encode(raw).decode("ascii")
    except (OSError, ValueError):
        pass
    return False


def _check_media(row, path, outgoing):
    # GOWS may find an ID without checking the chat in the URL.
    identity = unquote(urlsplit(path).path.rsplit("/", 1)[1])
    _, peer, ref = identity.split("_", 2)
    require(isinstance(row, dict) and row.get("id") == identity
            and row.get("fromMe") is outgoing and row.get("hasMedia") is True)
    raw = row.get("_data")
    info = raw.get("Info") if isinstance(raw, dict) else None
    require(isinstance(info, dict) and info.get("ID") == ref and info.get("IsGroup") is False
            and info.get("IsFromMe") is outgoing)
    for address in (row.get("from"), info.get("Chat")):
        require(isinstance(address, str) and address.replace("@s.whatsapp.net", "@c.us") == peer)
    if outgoing:
        message = raw.get("Message") or {}
        doc = message.get("documentMessage") if isinstance(message, dict) else None
        require(raw.get("IsReal") is True and isinstance(doc, dict)
                and not any(raw.get(k) for k in ("IsViewOnce", "IsViewOnceV2", "IsViewOnceV2Extension",
                                                 "IsEphemeral", "IsEdit"))
                and not doc.get("viewOnce") and not (doc.get("contextInfo") or {}).get("expiration")
                and doc.get("fileSHA256") and doc.get("fileLength"))
        return doc["fileSHA256"], doc["fileLength"]


def dispatch(name, route, method, path, data, session, query, send, remote, fetch):
    try:
        kind = allow(name, route, method, path, data)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise PermissionError() from None
    if kind == "query":
        return query(name, path)
    if kind == "reserved":
        return send(name, path, data)
    session(name)
    if kind == "add":
        # Also guard direct relay clients. Never permit a replacement that loses a known ID.
        current = remote(name, path)
        require(isinstance(current, list) and len(current) < 256)
        previous = {match(row["id"], "[0-9]{1,32}") for row in current}
        requested = {row["id"] for row in data["labels"]}
        require(len(previous) == len(current) and previous < requested and len(requested - previous) == 1)
    if kind == "own_document":
        meta = remote(name, path.removesuffix("true") + "false", method="GET")
        fingerprint = _check_media(meta, path, True)
    result = remote(name, path, data, method=method, status_only=kind in ("status", "add", "updated"))
    if kind in ("status", "add", "updated"):
        return True
    if kind in ("history_media", "own_document"):
        actual = _check_media(result, path, kind == "own_document")
        if kind == "own_document":
            require(actual == fingerprint)
        return result
    if kind == "group":
        return {k: result[k] for k in ("JID", "Name", "Topic") if k in result}
    if kind == "presence":
        return dict(id=result["id"], presences=[
            dict(participant=r["participant"], lastKnownPresence=r.get("lastKnownPresence"))
            for r in result.get("presences") or []
        ])
    if kind in ("labels", "member", "participants"):
        keys, limit = {
            "labels": (("id", "name", "type", "isActive"), 256),
            "member": (("Error",), 1),
            "participants": (("id", "pn", "role"), 4096),
        }[kind]
        require(isinstance(result, list) and len(result) <= limit)
        return [{k: row[k] for k in keys if k in row} for row in result]
    if kind in ("picture", "contact"):
        url = result.get("url" if kind == "picture" else "profilePictureURL")
        return {"cc_photo": photo(url, fetch)}
    key = {"message": "id", "created": "JID"}[kind]
    return {key: result.get(key)}
