"""Loopback-only deterministic Chat Completions fixture for staging."""

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            self.send_json(200, {"object": "list", "data": [{"id": "staging-fixture", "object": "model"}]})
        else:
            self.send_json(404, {"error": "unknown fixture endpoint"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/chat/completions" or not 0 < length <= 250_000:
            self.send_json(400, {"error": "invalid fixture request"})
            return
        request = json.loads(self.rfile.read(length))
        model = str(request.get("model", ""))
        # Contract summary only (never prompt bodies): what the bridge sent.
        print("contract", json.dumps({
            "model": model,
            "token_field": "max_completion_tokens" if "max_completion_tokens" in request
            else "max_tokens" if "max_tokens" in request else "-",
            "reasoning_effort": request.get("reasoning_effort", "-"),
            "temperature": "temperature" in request,
            "roles": [m.get("role") for m in request.get("messages", [])],
        }), flush=True)
        if model.startswith("gpt-6") and "max_tokens" in request:
            # Modern OpenAI reasoning models reject the legacy field.
            self.send_json(400, {"error": {"message": "Unsupported parameter: 'max_tokens'",
                                           "type": "invalid_request_error", "param": "max_tokens",
                                           "code": "unsupported_parameter"}})
            return
        text = " ".join(str(message.get("content", "")) for message in request["messages"]).casefold()
        if "you classify one chat line" in text:
            # Bot-action intent classifier: a deterministic stand-in keyed on the quoted line.
            whisper = text.rsplit("line:", 1)[-1]
            food = any(w in whisper for w in ("food", "bread", "eat"))
            water = any(w in whisper for w in ("water", "drink"))
            if any(w in whisper for w in ("top me off", "heal me")):
                intent = {"intent": "heal_requester", "supplies": "none"}
            elif any(w in whisper for w in ("motw", "fort", " ai", "int ", "buff")):
                buff = ("mark_of_the_wild" if "motw" in whisper else "fortitude" if "fort" in whisper
                        else "arcane_intellect" if (" ai" in whisper or "int " in whisper) else "any")
                intent = {"intent": "buff_requester", "supplies": "none", "buff": buff}
            elif any(w in whisper for w in ("healthstone", "cookie")):
                intent = {"intent": "provide_healthstone", "supplies": "none"}
            elif any(w in whisper for w in ("portal", "port ")):
                city = next((c for c in ("stormwind", "ironforge", "dalaran") if c in whisper), "none")
                intent = {"intent": "open_portal", "supplies": "none", "destination": city}
            elif food or water:
                intent = {"intent": "provide_supplies",
                          "supplies": "both" if food and water else "food" if food else "water"}
            else:
                intent = {"intent": "none", "supplies": "none"}
            print("action_intent", intent["intent"], intent["supplies"], flush=True)
            self.send_json(200, {
                "id": "chatcmpl-staging", "object": "chat.completion", "created": int(time.time()),
                "model": model or "staging-fixture",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(intent)}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })
            return
        # Prompts quote earlier turns, so the fixture keys off the keyword that
        # appears LAST (the current turn), not the first one in the transcript.
        fixtures = {
            "who starts this quest": ("who_conversation", "no idea, check the board by the gate"),
            "stagehello": ("hello", "hey, whats up"),
            "stagegen": ("general", "patrol turns at the bridge"),
            "stageparty": ("party", "mana sec"),
            "stagefollow": ("unexpected-control", ""),
            "@follow": ("unexpected-control", ""),
        }
        found = max(((text.rfind(key), key) for key in fixtures if key in text), default=None)
        label, line = fixtures[found[1]] if found else ("other", "")
        if not found and "<rss_data>" in text:
            label, line = "rss", "stagerss realm news says the anniversary raid tier opens next week"
        elif not found and "general channel" in text:
            label, line = "ambient", "stageambient quiet out here today"
        elif not found and "stagegen" not in text and "general chat" in text and "redridge" in text:
            label, line = "general_reply", "stageanswer east road through elwynn, then the lakeshire bridge"
        # Only fixture classes and engine markers, never prompt bodies.
        surface = "surface" if "surface (" in text else "-"
        print(label, surface, flush=True)
        self.send_json(200, {
            "id": "chatcmpl-staging", "object": "chat.completion",
            "created": int(time.time()), "model": model or "staging-fixture",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps({"message": line}),
            }}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 11479), FixtureHandler) as server:
        server.serve_forever()
