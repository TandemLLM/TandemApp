"""SRV-487: no attachment is ever inlined past the window, and a request that does not fit names
its cause. CPU only, the fake engine.

THE CASE (live, 2026-10-15, chat 01M4ZSH3DEEX2G3X11YK1RND30): a Medium article saved as HTML,
9,455,990 bytes, its figures embedded as base64 `data:` URIs, went into the prompt whole (2,363,997
tokens) and the run failed with "Start a new chat". Now every attachment is saved under the chat's
/workspace/uploads/, a text file over the budget is one line with its path, and the error names
the attachment.

Run: python tests/test_chatd_attach.py
"""

from __future__ import annotations

import base64
import json
import os

from chatd_util import Chat, run_all

from chatd import attach, render
from chatd.agent import too_long_words


def upload(c: Chat, name: str, mime: str, data: bytes) -> dict:
    b = "XyZ"
    raw = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
           f"Content-Type: {mime}\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    return c.ok("POST", "/attachments", raw=raw,
                headers={"Content-Type": f"multipart/form-data; boundary={b}"})


def test_the_budget_is_a_quarter_of_the_free_room_at_most_32k():
    assert attach.budget(262_144, 0) == 32_000
    assert attach.budget(262_144, 200_000) == 15_536
    assert attach.budget(262_144, 300_000) == 0
    assert attach.budget(0, 10**9) == 32_000                # the window unknown


def test_an_html_page_with_embedded_images_goes_as_one_line_and_a_file():
    c = Chat()
    try:
        cid = c.new()
        blob = base64.b64encode(os.urandom(600_000)).decode()
        page = (f"<html><body><h1>TandemLLM and StairCut</h1><img src=\"data:image/gif;base64,"
                f"{blob}\"></body></html>").encode()
        att = upload(c, "TandemLLM-and-StairCut.html", "text/html", page)
        assert att["kind"] == "text" and att["tokens"] > 200_000 and att["inline"] is False
        c.ok("POST", f"/conversations/{cid}/messages",
             {"client_msg_id": "a1", "text": "write an X post about this article",
              "attachments": [att["id"]]})
        s = c.wait_idle(cid)
        assert s["messages"][-1]["status"] == "done", s["messages"][-1]
        sent = c.last_body()["messages"][-1]["content"]
        assert sent == ("write an X post about this article\n\n[Attached file TandemLLM-and-"
                        f"StairCut.html: 781 KB, about {att['tokens']:,} tokens: too long to "
                        "include. It is saved at /workspace/uploads/TandemLLM-and-StairCut.html.]")
        a = s["messages"][0]["attachments"][0]
        assert a["inline"] is False and a["path"] == "/workspace/uploads/TandemLLM-and-StairCut.html"
        assert open(os.path.join(c.data, "workspaces", cid, "uploads",
                                 "TandemLLM-and-StairCut.html"), "rb").read() == page
        assert any("[attach]" in ln and "over the budget" in ln for ln in c.lines)
        assert str(att["tokens"]) not in json.dumps(c.snap(cid)["context"]), \
            "the line counts in the window, not the file"
        # the next turn renders the same bytes for that message (the engine's prefix cache)
        c.ok("POST", f"/conversations/{cid}/messages", {"client_msg_id": "a2", "text": "shorter"})
        c.wait_idle(cid)
        assert [m for m in c.last_body()["messages"] if m["role"] == "user"][0]["content"] == sent
    finally:
        c.close()


def test_a_small_file_is_inlined_as_before_and_saved_too():
    c = Chat()
    try:
        cid = c.new()
        att = upload(c, "notes.txt", "text/plain", b"line one\nline two")
        assert att["inline"] is True
        img = upload(c, "shot.png", "image/png", b"\x89PNG\r\n\x1a\nfake")
        c.ok("POST", f"/conversations/{cid}/messages",
             {"client_msg_id": "a1", "text": "read it", "attachments": [att["id"], img["id"]]})
        s = c.wait_idle(cid)
        got = s["messages"][0]["attachments"]
        assert c.last_body()["messages"][-1]["content"] == (
            "read it\n\n```notes.txt\nline one\nline two\n```"
            + attach.image_no_vision_line(got[1])
        )
        assert [g.get("path") for g in got] == ["/workspace/uploads/notes.txt",
                                               "/workspace/uploads/shot.png"]
        assert got[0]["inline"] is True and "inline" not in got[1]
        up = os.path.join(c.data, "workspaces", cid, "uploads")
        assert sorted(os.listdir(up)) == ["notes.txt", "shot.png"]
    finally:
        c.close()


def test_an_attached_image_on_a_non_vision_model_tells_the_model_clearly():
    c = Chat()
    try:
        cid = c.new()
        img = upload(c, "shot.png", "image/png", b"\x89PNG\r\n\x1a\nfake")
        c.ok("POST", f"/conversations/{cid}/messages",
             {"client_msg_id": "img1", "text": "describe the image", "attachments": [img["id"]]})
        s = c.wait_idle(cid)
        assert s["messages"][-1]["status"] == "done", s["messages"][-1]
        first_user = c.last_body()["messages"][-1]
        assert isinstance(first_user["content"], str)
        assert "[Attached image shot.png:" in first_user["content"]
        assert "/workspace/uploads/shot.png" in first_user["content"]
        assert "does not read images" in first_user["content"]
        # the next turn renders the exact same bytes for that message (prefix-cache invariant)
        c.ok("POST", f"/conversations/{cid}/messages", {"client_msg_id": "img2", "text": "ok"})
        c.wait_idle(cid)
        users = [m for m in c.last_body()["messages"] if m["role"] == "user"]
        assert users[0]["content"] == first_user["content"]

        # with vision=True, the image goes as image_url without the no-vision text line
        msg = s["messages"][0]
        vis = render._user(msg, True, lambda _a: b"\x89PNG\r\n\x1a\nfake")
        assert isinstance(vis["content"], list)
        assert any(p.get("type") == "image_url" for p in vis["content"])
        assert "does not read images" not in vis["content"][0]["text"]

        # an unplaced image renders cleanly without duplicating unplaced_line
        unplaced = {**msg, "attachments": [{"id": "u1", "name": "shot.png", "kind": "image",
                                             "bytes": 12, "unplaced": "disk full"}]}
        out = render._user(unplaced, False, lambda _a: b"\x89PNG\r\n\x1a\nfake")["content"]
        assert out.count("disk full") == 1
        assert "not shown to you" in out
        assert "Normal file operations" in out

        # Invariant attachment prompt mentions inspect_image conditionally without mutating history
        assert "does not read images" in first_user["content"]
        assert "If inspect_image is available in your tools" in first_user["content"]
    finally:
        c.close()


def test_tool_image_on_a_non_vision_model_says_image_not_shown():
    img = {"id": "i1", "name": "shot.png", "mime": "image/png"}
    call = {"type": "tool_call", "id": "c1", "name": "read_file", "step": 1, "status": "done",
            "input": json.dumps({"path": "/workspace/uploads/shot.png"}),
            "output": {"content": "/workspace/uploads/shot.png: an image, 12 bytes",
                       "images": [img], "is_error": False}}
    msg = {"role": "assistant", "parts": [call]}
    no_vis = render._assistant(msg, False, lambda _a: b"\x89PNG\r\n\x1a\nfake")
    assert no_vis[1]["role"] == "tool"
    assert isinstance(no_vis[1]["content"], str)
    assert no_vis[1]["content"].endswith(render.NO_VISION_IMAGE)

    with_vis = render._assistant(msg, True, lambda _a: b"\x89PNG\r\n\x1a\nfake")
    assert isinstance(with_vis[1]["content"], list)
    assert render.NO_VISION_IMAGE not in with_vis[1]["content"][0]["text"]

    verify_msg = {"role": "assistant", "parts": [{**call, "name": "render_page",
                                                   "harness": "verify"}]}
    verify_out = render._assistant(verify_msg, False, lambda _a: b"\x89PNG\r\n\x1a\nfake")
    assert render.NO_VISION_IMAGE not in verify_out[1]["content"]


def test_inspect_image_vision_helper_end_to_end():
    import fake_backend
    from chatd import tools as T
    from test_chatd_agent import calls, requests

    cards = {
        "hy4-text": {"owned_by": "local",
                     "tandem": {"capabilities": {"thinking": True, "tools": True, "vision": False}}},
        "vlm-local": {"owned_by": "proxy",
                      "tandem": {"backend": "proxy", "kind": "vllm", "name": "Local VLM",
                                 "capabilities": {"thinking": False, "tools": True, "vision": True}}},
        "generic-vlm": {"owned_by": "proxy",
                        "tandem": {"backend": "proxy", "kind": "generic", "name": "Generic VLM",
                                   "capabilities": {"thinking": False, "tools": True, "vision": True}}},
        "cloud-vision": {"owned_by": "proxy",
                         "tandem": {"backend": "cloud", "cloud": True, "name": "Cloud Vision Flash",
                                    "capabilities": {"thinking": False, "tools": True, "vision": True}}},
    }
    srv, port = fake_backend.start(models=["hy4-text", "vlm-local", "generic-vlm", "cloud-vision"])
    srv.fake.cards = cards
    c = Chat(fake=(srv, port))
    try:
        caps = c.ok("GET", "/capabilities")
        assert caps["vision_helper"] == {"default": "off", "auto": "vlm-local"}, caps
        assert caps["defaults"]["vision_helper"] is None
        tool_ids = {t["id"] for t in c.ok("GET", "/tools")}
        assert "inspect_image" in tool_ids

        # By default (`vision_helper.default == "off"`), text-only models NEVER auto-route images to a helper
        cid = c.new()
        assert c.ok("GET", f"/conversations/{cid}")["settings"]["vision_helper"] is None
        info = c.svc.model_info("hy4-text")
        assert "inspect_image" not in [t.name for t in c.svc.tools_for(c.svc.settings_of(cid), info, cid)]

        # Native vision models (`capabilities.vision: True`, e.g. Hy4-flash with `--vision on`) send `image_url`
        # directly to the active model and never offer `inspect_image`
        cid_vis = c.new()
        c.ok("PATCH", f"/conversations/{cid_vis}/settings", {"model": "vlm-local"})
        img_nat = upload(c, "native.png", "image/png", b"\x89PNG\r\n\x1a\nfake")
        c.ok("POST", f"/conversations/{cid_vis}/messages", {
            "client_msg_id": "nat1", "text": "describe native image", "attachments": [img_nat["id"]],
        })
        s_vis = c.wait_idle(cid_vis)
        assert s_vis["messages"][-1]["status"] == "done"
        nat_req = requests(c)[-1]
        assert not any(t["function"]["name"] == "inspect_image" for t in nat_req.get("tools") or [])
        nat_content = nat_req["messages"][-1]["content"]
        assert isinstance(nat_content, list) and any(p.get("type") == "image_url" for p in nat_content)

        # Explicit opt-in (`PATCH /defaults {"vision_helper": "auto"}`) enables `inspect_image` for text-only models
        c.ok("PATCH", "/defaults", {"vision_helper": "auto"})
        assert c.ok("GET", "/capabilities")["vision_helper"]["default"] == "auto"

        helper_calls = []
        orig_stream = c.svc.engine.stream

        def spy_stream(raw_body, headers, opened=None):
            b = json.loads(raw_body.decode())
            if b.get("model") == "vlm-local":
                helper_calls.append((b, dict(headers or {})))
            return orig_stream(raw_body, headers, opened=opened)

        c.svc.engine.stream = spy_stream

        img = upload(c, "shot.png", "image/png", b"\x89PNG\r\n\x1a\nfake")
        txt = upload(c, "notes.txt", "text/plain", b"hello")
        c.ok("POST", f"/conversations/{cid}/messages", {
            "client_msg_id": "v1",
            "text": calls(("inspect_image", {
                "path": "/workspace/uploads/shot.png",
                "question": "FAKE_SAY Blue chevron on dark circle",
            })),
            "attachments": [img["id"], txt["id"]],
        })
        s = c.wait_idle(cid)
        assert s["messages"][-1]["status"] == "done", s["messages"][-1]
        tool_call = next(p for p in s["messages"][-1]["parts"] if p.get("type") == "tool_call")
        assert tool_call["name"] == "inspect_image"
        assert tool_call["status"] == "done"
        assert "[Inspected /workspace/uploads/shot.png via Local VLM]" in tool_call["output"]["content"]
        assert "Blue chevron on dark circle" in tool_call["output"]["content"]

        # Main request included inspect_image tool and invariant attachment text
        main_req = [r for r in requests(c) if r.get("model") == "hy4-text"][0]
        assert any(t["function"]["name"] == "inspect_image" for t in main_req.get("tools") or [])
        assert "If inspect_image is available in your tools" in main_req["messages"][-1]["content"]

        # Stateless streamed helper request targeted vlm-local with X-Tandem: raw and image_url
        assert len(helper_calls) == 1
        h_body, h_hdrs = helper_calls[0]
        assert h_body["stream"] is True
        assert h_hdrs.get("X-QSE-Client") == "chat-app"
        assert h_hdrs.get("X-Tandem") == "raw"
        assert h_hdrs.get("X-Tandem-Memory") == "off"
        assert h_hdrs.get("X-Tandem-Cost") == "1"
        user_parts = h_body["messages"][1]["content"]
        assert user_parts[0] == {"type": "text", "text": "FAKE_SAY Blue chevron on dark circle"}
        assert user_parts[1]["type"] == "image_url"
        assert user_parts[1]["image_url"]["url"].startswith("data:image/png;base64,")

        # Security: non-image and traversal are rejected cleanly
        c.ok("POST", f"/conversations/{cid}/messages", {
            "client_msg_id": "v2",
            "text": calls(("inspect_image", {"path": "/workspace/uploads/notes.txt", "question": "read"})),
        })
        s2 = c.wait_idle(cid)
        tc2 = next(p for p in s2["messages"][-1]["parts"] if p.get("type") == "tool_call")
        assert tc2["status"] == "failed" and "not a supported image" in tc2["output"]["content"]

        c.ok("POST", f"/conversations/{cid}/messages", {
            "client_msg_id": "v3",
            "text": calls(("inspect_image", {"path": "/etc/passwd", "question": "read"})),
        })
        s3 = c.wait_idle(cid)
        tc3 = next(p for p in s3["messages"][-1]["parts"] if p.get("type") == "tool_call")
        assert tc3["status"] == "failed"

        # Scoped Always allow rule matches helper id only (never grants cloud fallback)
        rule = T.suggested_rule("inspect_image", {"path": "/w/a.png", "question": "q", "_helper": "vlm-local"})
        assert rule == {"tool": "inspect_image", "match": "vlm-local"}
        assert T.rule_matches({**rule, "decision": "allow"}, "inspect_image", {"_helper": "vlm-local"}) is True
        assert T.rule_matches({**rule, "decision": "allow"}, "inspect_image", {"_helper": "cloud-vision"}) is False

        # Generic remote endpoint & cloud helper both ask in auto mode; yolo allows
        c.ok("PATCH", f"/conversations/{cid}/settings", {"vision_helper": "generic-vlm", "permission_mode": "auto"})
        info = c.svc.model_info("hy4-text")
        assert c.svc._decide(cid, T.BY_NAME["inspect_image"], {"path": "/workspace/uploads/shot.png", "question": "q"}, c.svc.settings_of(cid)) == ("ask", None)

        c.ok("PATCH", f"/conversations/{cid}/settings", {"vision_helper": "cloud-vision", "permission_mode": "auto"})
        assert c.svc._decide(cid, T.BY_NAME["inspect_image"], {"path": "/workspace/uploads/shot.png", "question": "q"}, c.svc.settings_of(cid)) == ("ask", None)
        c.ok("PATCH", f"/conversations/{cid}/settings", {"permission_mode": "yolo"})
        assert c.svc._decide(cid, T.BY_NAME["inspect_image"], {"path": "/workspace/uploads/shot.png", "question": "q"}, c.svc.settings_of(cid)) == ("allow", "yolo")

        # Empty string resets override to null; off disables inspect_image in tools_for without rewriting history
        s_reset = c.ok("PATCH", f"/conversations/{cid}/settings", {"vision_helper": ""})
        assert s_reset["vision_helper"] is None
        c.ok("PATCH", f"/conversations/{cid}/settings", {"vision_helper": "off"})
        off_tools = [t.name for t in c.svc.tools_for(c.svc.settings_of(cid), info, cid)]
        assert "inspect_image" not in off_tools
        vis_tools = [t.name for t in c.svc.tools_for(c.svc.settings_of(cid), c.svc.model_info("vlm-local"), cid)]
        assert "inspect_image" not in vis_tools

        # Pre-existing chats stored before inspect_image existed inherit inspect_image, while explicit
        # per-chat tool opt-out (unchecking inspect_image in PATCH /settings) persists in tools_off
        legacy_tools = ["bash", "read_file", "write_file", "edit_file", "glob", "grep",
                        "web_search", "web_fetch", "render_page", "present", "library_search",
                        "library_read", "todo_write"]
        c.svc.store.run(
            "INSERT INTO conversations (id, title, created, updated, model, settings, ui) "
            "VALUES (?, 'New chat', 1, 1, 'hy4-text', ?, '{}')",
            ("01LEGACY", json.dumps({"model": "hy4-text", "tools": legacy_tools,
                                     "permission_mode": "yolo", "agents": True})),
        )
        legacy_snap = c.ok("GET", "/conversations/01LEGACY")
        assert "inspect_image" in legacy_snap["settings"]["tools"]
        assert any(t.name == "inspect_image"
                   for t in c.svc.tools_for(c.svc.settings_of("01LEGACY"), info, "01LEGACY"))
        opted_out = c.ok("PATCH", "/conversations/01LEGACY/settings", {"tools": legacy_tools})
        assert "inspect_image" not in opted_out["tools"]
        assert "inspect_image" in opted_out["tools_off"]
        assert "inspect_image" not in c.ok("GET", "/conversations/01LEGACY")["settings"]["tools"]
        assert not any(t.name == "inspect_image"
                       for t in c.svc.tools_for(c.svc.settings_of("01LEGACY"), info, "01LEGACY"))
        re_enabled = c.ok("PATCH", "/conversations/01LEGACY/settings",
                          {"tools": [*legacy_tools, "inspect_image"]})
        assert "inspect_image" in re_enabled["tools"]
        assert "inspect_image" not in re_enabled["tools_off"]

        # Default patch updates global vision_helper default & rejects empty default
        d_after = c.ok("PATCH", "/defaults", {"vision_helper": "cloud-vision"})
        assert d_after["vision_helper"] is None
        assert c.ok("GET", "/capabilities")["vision_helper"]["default"] == "cloud-vision"
        st_bad, _, _ = c.call("PATCH", "/defaults", {"vision_helper": ""})
        assert st_bad == 400
    finally:
        c.close()
        srv.shutdown()


def test_two_attachments_share_one_budget_and_names_never_clash():
    c = Chat()
    try:
        cid = c.new()
        body = ("x" * 99 + "\n").encode() * 1_000            # 25,000 tokens each
        a1 = upload(c, "notes.txt", "text/plain", body)
        a2 = upload(c, "notes.txt", "text/plain", body)
        c.ok("POST", f"/conversations/{cid}/messages",
             {"client_msg_id": "a1", "text": "compare", "attachments": [a1["id"], a2["id"]]})
        s = c.wait_idle(cid)
        got = s["messages"][0]["attachments"]
        assert [g["inline"] for g in got] == [True, False]
        assert [g["path"] for g in got] == ["/workspace/uploads/notes.txt",
                                           "/workspace/uploads/notes-2.txt"]
    finally:
        c.close()


def test_an_edit_measures_the_budget_on_the_branch_it_goes_on():
    c = Chat()
    try:
        real = c.svc.model_info
        c.svc.model_info = lambda mid: {**real(mid), "max_len": 65_536}
        cid = c.new()
        c.send(cid, "hi")
        first = c.wait_idle(cid)["messages"][-1]["id"]
        c.send(cid, "word " * 30_000)                       # the head's branch: ~30,000 tokens
        c.wait_idle(cid)
        att = upload(c, "notes.txt", "text/plain", ("x" * 99 + "\n").encode() * 480)
        assert 8_848 < att["tokens"] < 16_356, att          # over the head's budget, not the edit's
        c.ok("POST", f"/conversations/{cid}/messages",
             {"client_msg_id": "e1", "text": "read this", "parent_id": first,
              "attachments": [att["id"]]})
        s = c.wait_idle(cid)
        assert s["messages"][-2]["attachments"][0]["inline"] is True, s["messages"][-2]
        assert "```notes.txt\n" in c.last_body()["messages"][-1]["content"]
    finally:
        c.close()


def test_an_attachment_from_before_renders_as_it_did():
    data = b"line one\nline two"
    old = {"id": "a", "name": "notes.txt", "kind": "text", "tokens": 5}
    msg = {"role": "user", "parts": [{"type": "text", "text": "read it"}], "attachments": [old]}
    assert render._user(msg, False, lambda a: data)["content"] == \
        "read it\n\n```notes.txt\nline one\nline two\n```"
    huge = dict(old, tokens=2_363_997, bytes=9_455_990)
    out = render._user(dict(msg, attachments=[huge]), False, lambda a: data)["content"]
    assert out == ("read it\n\n[Attached file notes.txt: 9.0 MB, about 2,363,997 tokens: too long "
                   "to include. It was attached before attachments were saved to the workspace.]")


def test_a_request_that_does_not_fit_names_the_attachment():
    user = {"role": "user", "parts": [{"type": "text", "text": "Here is the article of medium"}],
            "attachments": [{"name": "TandemLLM-and-StairCut.html", "kind": "text",
                             "tokens": 2_363_997, "inline": True}]}
    w = too_long_words(2_875_364, 262_144, [user], {"messages": []}, None)
    assert w == ("This request is about 2,875,364 tokens and the model's window is 262,144: there "
                 "is no room left for an answer. The cause is the attachment TandemLLM-and-"
                 "StairCut.html in your message (\"Here is the article of medium\"): about "
                 "2,363,997 tokens. Edit that message and leave the file out, or attach a "
                 "shorter one.")
    assert "Start a new chat" not in w
    body = {"messages": [{"role": "system", "content": "s"},
                         {"role": "tool", "tool_call_id": "c", "content": "x" * 400_000}]}
    w = too_long_words(270_000, 262_144, [], body, None)
    assert "The largest part is a tool result, about 1" in w and "branch off before it" in w


if __name__ == "__main__":
    run_all(globals())
