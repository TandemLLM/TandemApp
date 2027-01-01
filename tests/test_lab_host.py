"""The Lab host extension (lab_host.py) against a fake engine host. Standard library only."""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                     # the app's root: lab_host.py sits there
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import lab_host  # noqa: E402


class FakeRefusal(Exception):
    """What the engine's host hands an extension as `Refusal` (server/ext.py)."""


class FakeHost:
    def __init__(self):
        self.lines = []
        self.state = {}
        self.lock = threading.Lock()
        self.tokenizer = None
        self.metrics = None
        self.engine = {}
        self.args = {}
        self.ext_dir = None
        self.Refusal = FakeRefusal

    def log(self, line):
        self.lines.append(line)


class FakeRequest:
    def __init__(self, method, path, refuse=False):
        self.method, self.path = method, path
        self.query, self.headers, self.body = "", {}, None
        self.peer, self.auth = "127.0.0.1", None
        self.session_token = self.session = None
        self.refuse = refuse

    def allowed(self, route):
        return (401, {}, {"error": {"type": "unauthorized"}}) if self.refuse else None


def matches(prefix, path):                       # the contract's rule (server/ext.py `_matches`)
    if prefix.endswith("/"):
        return path.startswith(prefix) or path == prefix.rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


def dispatch(lab, request):
    """What the engine does: the first route whose method and prefix match."""
    want = request.method.upper()
    for route in lab.routes:
        method = str(route.get("method") or "*").upper()
        if (method == want or (method == "*" and want != "OPTIONS")) and matches(route["prefix"], request.path):
            return route["handler"](request)
    return None


PLUGIN = '''
EXT_API = "3.4"
NAME = "alpha"
VERSION = "1.0"
HOTLINE

def hello(request):
    return 200, {"Content-Type": "application/json"}, {"hello": "alpha"}

def boom(request):
    raise RuntimeError("no")

def start(host):
    class Obj:
        routes = [{"method": "GET", "prefix": "/v1/lab/PID/hello", "handler": hello},
                  {"method": "*", "prefix": "/v1/lab/PID/boom", "handler": boom}]
        models = []
        knobs = ["TANDEM_LAB_PID"]
        def health(self):
            return {"ok": True}
        def stop(self):
            host.log("PID stopped")
    return Obj()
'''


HOOKS = '''
EXT_API = "3.4"
NAME = "hooked"
VERSION = "1.0.0"

def start(host):
    class Obj:
        routes = []
        models = []
        knobs = []
        def health(self):
            return {}
        def stop(self):
            pass
        def prompt(self, plan, ids, info):
            return list(ids) + [999]
        def extras(self, plan, point, info):
            return [{"kind": "line", "data": "PID"}]
        def finish(self, plan, row):
            host.log("PID finished")
    return Obj()
'''

HOOKS_RAISING = HOOKS.replace("return list(ids) + [999]", "raise RuntimeError('no prompt')")


class LabHostTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="lab-test-")
        os.environ["TANDEM_LAB_DIR"] = self.root
        self.host = FakeHost()

    def tearDown(self):
        os.environ.pop("TANDEM_LAB_DIR", None)
        shutil.rmtree(self.root, ignore_errors=True)

    def plugin(self, pid, source=None, enabled=True, hot=True):
        directory = os.path.join(self.root, "plugins", pid, "engine")
        os.makedirs(directory, exist_ok=True)
        text = (source or PLUGIN).replace("PID", pid).replace("HOTLINE", "HOT = True" if hot else "")
        with open(os.path.join(directory, "ext.py"), "w", encoding="utf-8") as fh:
            fh.write(text)
        return {"version": "1.0", "kind": "extension", "reload": "hot" if hot else "restart", "enabled": enabled}

    def state(self, plugins):
        with open(os.path.join(self.root, "state.json"), "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "epoch": "default", "plugins": plugins}, fh)

    def read_state(self):
        with open(os.path.join(self.root, "state.json"), "r", encoding="utf-8") as fh:
            return json.load(fh)

    def start(self):
        return lab_host.start(self.host)

    # ------------------------------------------------------------------ loading
    def test_an_enabled_plugin_is_loaded_and_its_route_answers(self):
        self.state({"alpha": self.plugin("alpha")})
        lab = self.start()
        status, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/hello"))
        self.assertEqual((status, body), (200, {"hello": "alpha"}))
        self.assertIn("alpha", lab.plugins)

    def test_a_disabled_plugin_is_not_loaded(self):
        self.state({"alpha": self.plugin("alpha", enabled=False)})
        lab = self.start()
        self.assertEqual(lab.plugins, {})
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/hello"))[0], 404)

    def test_a_route_outside_the_plugin_prefix_is_refused(self):
        source = PLUGIN.replace("/v1/lab/PID/", "/v1/engine/PID/")
        self.state({"alpha": self.plugin("alpha", source=source)})
        lab = self.start()
        self.assertEqual(lab.plugins, {})
        self.assertIn("not {method, prefix, handler} under /v1/lab/alpha/", lab.load_errors["alpha"])

    def test_a_plugins_own_modules_import_as_siblings_of_ext(self):
        source = '''
from . import helper

EXT_API = "3.4"
NAME = "alpha"
VERSION = "1.0"
HOT = True

def hello(request):
    return 200, {"Content-Type": "application/json"}, {"hello": helper.WORD}

def start(host):
    class Obj:
        routes = [{"method": "GET", "prefix": "/v1/lab/alpha/hello", "handler": hello}]
        models = []
        knobs = []
        def health(self):
            return {}
        def stop(self):
            pass
    return Obj()
'''
        self.state({"alpha": self.plugin("alpha", source=source)})
        with open(os.path.join(self.root, "plugins", "alpha", "engine", "helper.py"), "w", encoding="utf-8") as fh:
            fh.write("WORD = 'sibling'\n")
        lab = self.start()
        status, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/hello"))
        self.assertEqual((status, body), (200, {"hello": "sibling"}))

    def test_a_re_enabled_plugin_imports_its_modules_again(self):
        source = '''
from . import helper

EXT_API = "3.4"
NAME = "alpha"
VERSION = "1.0"
HOT = True

def hello(request):
    return 200, {"Content-Type": "application/json"}, {"hello": helper.WORD}

def start(host):
    class Obj:
        routes = [{"method": "GET", "prefix": "/v1/lab/alpha/hello", "handler": hello}]
        models = []
        knobs = []
        def health(self):
            return {}
        def stop(self):
            pass
    return Obj()
'''
        helper = os.path.join(self.root, "plugins", "alpha", "engine", "helper.py")
        self.state({"alpha": self.plugin("alpha", source=source)})
        with open(helper, "w", encoding="utf-8") as fh:
            fh.write("WORD = 'one'\n")
        lab = self.start()
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/hello"))[2], {"hello": "one"})
        # a hot disable drops the plugin's modules; an edited sibling is imported again on enable
        self.state({"alpha": self.plugin("alpha", source=source, enabled=False)})
        lab.reload()
        self.assertNotIn("tandem_lab_plugin_alpha", sys.modules)
        self.assertNotIn("tandem_lab_plugin_alpha.helper", sys.modules)
        with open(helper, "w", encoding="utf-8") as fh:
            fh.write("WORD = 'two (edited)'\n")
        self.state({"alpha": self.plugin("alpha", source=source)})
        lab.reload()
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/hello"))[2], {"hello": "two (edited)"})

    def test_a_plugin_loads_after_the_plugins_it_needs(self):
        base = '''
EXT_API = "3.4"
NAME = "z-base"
VERSION = "1.0"
HOT = True
WORD = "base"

def start(host):
    class Obj:
        routes = []
        models = []
        knobs = []
        def health(self):
            return {}
        def stop(self):
            pass
    return Obj()
'''
        needy = '''
from importlib import import_module

base = import_module("tandem_lab_plugin_z_base")

EXT_API = "3.4"
NAME = "a-needy"
VERSION = "1.0"
HOT = True

def hello(request):
    return 200, {"Content-Type": "application/json"}, {"hello": base.WORD}

def start(host):
    class Obj:
        routes = [{"method": "GET", "prefix": "/v1/lab/a-needy/hello", "handler": hello}]
        models = []
        knobs = []
        def health(self):
            return {}
        def stop(self):
            pass
    return Obj()
'''
        self.state({"z-base": self.plugin("z-base", source=base), "a-needy": self.plugin("a-needy", source=needy)})
        with open(os.path.join(self.root, "plugins", "a-needy", "lab.toml"), "w", encoding="utf-8") as fh:
            fh.write('[plugin]\nid = "a-needy"\nneeds = ["z-base"]\n')
        lab = self.start()                                # id order would load a-needy first
        self.assertEqual(lab.load_errors, {})
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/a-needy/hello"))[2], {"hello": "base"})

    def test_the_host_refuses_to_break_a_needs_chain(self):
        def source(name):
            return f'''
EXT_API = "3.4"
NAME = "{name}"
VERSION = "1.0"
HOT = True

def start(host):
    class Obj:
        routes = []
        models = []
        knobs = []
        def health(self):
            return {{}}
        def stop(self):
            pass
    return Obj()
'''
        self.state({"base": self.plugin("base", source=source("base"), enabled=False),
                    "needy": self.plugin("needy", source=source("needy"), enabled=False)})
        with open(os.path.join(self.root, "plugins", "needy", "lab.toml"), "w", encoding="utf-8") as fh:
            fh.write('[plugin]\nid = "needy"\nneeds = ["base"]\n')
        lab = self.start()

        def post(pid, what):
            return dispatch(lab, FakeRequest("POST", f"/v1/lab/plugins/{pid}/{what}"))

        st, _, body = post("needy", "enable")               # its `needs` is not enabled yet
        self.assertEqual(st, 409)
        self.assertEqual((body["error"]["type"], body["error"]["needs"]), ("needs_plugins", ["base"]))
        self.assertEqual(post("base", "enable")[0], 200)
        self.assertEqual(post("needy", "enable")[0], 200)
        st, _, body = post("base", "disable")               # needy is on and needs it
        self.assertEqual(st, 409)
        self.assertEqual((body["error"]["type"], body["error"]["dependants"]), ("needs_dependants", ["needy"]))
        self.assertEqual(post("needy", "disable")[0], 200)
        self.assertEqual(post("base", "disable")[0], 200)
        self.assertEqual(lab.plugins, {})

    def test_safe_mode_loads_nothing(self):
        self.state({"alpha": self.plugin("alpha")})
        open(os.path.join(self.root, "safe-mode"), "w").close()
        lab = self.start()
        self.assertEqual(lab.plugins, {})
        status, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/status"))
        self.assertTrue(body["safe_mode"])

    def test_an_unreadable_state_starts_with_no_plugins_and_says_so(self):
        with open(os.path.join(self.root, "state.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        lab = self.start()                                   # the host never refuses to start
        self.assertEqual(lab.plugins, {})
        self.assertIn("state.json is unreadable", lab.health()["lab"]["state_error"])

    def test_stop_calls_the_plugins(self):
        self.state({"alpha": self.plugin("alpha")})
        lab = self.start()
        lab.stop()
        self.assertIn("alpha stopped", self.host.lines)
        self.assertEqual(lab.plugins, {})

    # ------------------------------------------------------------------ what the engine reads
    def test_the_object_meets_the_contract(self):
        self.state({"alpha": self.plugin("alpha")})
        lab = self.start()
        for hook in ("health", "plan", "prompt", "supervisor", "extras", "follow_ups", "finish", "stop"):
            self.assertTrue(callable(getattr(lab, hook)), hook)
        for attr in ("routes", "models", "knobs"):
            self.assertIsInstance(getattr(lab, attr), list, attr)
        for route in lab.routes:
            self.assertTrue(route["prefix"].startswith("/v1/lab/"))
            self.assertTrue(callable(route["handler"]))
        self.assertEqual(lab.plan({}), None)
        self.assertEqual(lab.prompt(None, [1, 2], {}), [1, 2])
        self.assertEqual(lab.supervisor(None, {}), None)
        self.assertEqual(lab.extras(None, "start", {}), [])
        self.assertEqual(lab.follow_ups(None, {}), [])
        self.assertIsNone(lab.finish(None, {}))
        self.assertEqual(lab.knobs, ["TANDEM_LAB_DIR", "TANDEM_LAB_alpha"])
        self.assertEqual(lab.health()["lab"]["plugins"][0]["health"], {"ok": True})

    # ------------------------------------------------------------------ the host's own routes
    def test_status_lists_plugins(self):
        self.state({"alpha": self.plugin("alpha"), "beta": self.plugin("beta", enabled=False)})
        lab = self.start()
        status, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/status"))
        self.assertEqual(status, 200)
        self.assertEqual([(p["id"], p["loaded"], p["enabled"]) for p in body["plugins"]],
                         [("alpha", True, True), ("beta", False, False)])
        self.assertEqual(body["plugins"][0]["routes"], ["/v1/lab/alpha/boom", "/v1/lab/alpha/hello"])

    def test_a_plugin_id_that_is_not_kebab_case_is_ignored(self):
        # an id becomes a path under plugins/: "../evil" must never be opened
        self.state({"alpha": self.plugin("alpha"), "../evil": {"version": "1.0", "kind": "extension", "enabled": True}})
        lab = self.start()
        self.assertEqual(sorted(lab.plugins), ["alpha"])
        self.assertEqual(lab.load_errors, {})
        _, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/status"))
        self.assertEqual([p["id"] for p in body["plugins"]], ["alpha"])

    def test_a_reserved_id_cannot_shadow_the_hosts_routes(self):
        # "plugins" and "status" are where the host's own routes live: a plugin may not take them
        self.state({"plugins": self.plugin("plugins"), "status": self.plugin("status"), "alpha": self.plugin("alpha")})
        lab = self.start()
        self.assertEqual(sorted(lab.plugins), ["alpha"])
        status, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/status"))
        self.assertEqual((status, [p["id"] for p in body["plugins"]]), (200, ["alpha"]))
        self.assertEqual(dispatch(lab, FakeRequest("POST", "/v1/lab/plugins/alpha/disable"))[0], 200)
        self.assertNotIn("alpha", lab.plugins)

    # ------------------------------------------------------------------ the request-path hooks
    def test_hooks_are_forwarded_to_the_plugin_that_defines_them(self):
        self.state({"alpha": self.plugin("alpha", source=HOOKS), "beta": self.plugin("beta")})
        lab = self.start()
        self.assertEqual(sorted(lab.plugins), ["alpha", "beta"])
        self.assertEqual(lab.prompt(None, [1, 2], {}), [1, 2, 999])
        self.assertEqual(lab.extras(None, "block", {}), [{"kind": "line", "data": "alpha"}])
        self.assertEqual(lab.follow_ups(None, {}), [])
        lab.finish(None, {})
        self.assertIn("alpha finished", self.host.lines)

    def test_only_one_plugin_may_own_prompt(self):
        self.state({"alpha": self.plugin("alpha", source=HOOKS), "beta": self.plugin("beta", source=HOOKS)})
        lab = self.start()
        self.assertEqual(sorted(lab.plugins), ["alpha"])              # the first by id owns it
        self.assertIn("already owned by alpha", lab.load_errors["beta"])

    def test_a_raising_hook_answers_the_headless_value_and_is_counted(self):
        self.state({"alpha": self.plugin("alpha", source=HOOKS_RAISING)})
        lab = self.start()
        self.assertEqual(lab.prompt(None, [1, 2], {}), [1, 2])
        self.assertEqual(lab.plugins["alpha"].errors, {"prompt": 1})

    def test_a_refusal_from_a_plugins_plan_passes_to_the_engine(self):
        source = HOOKS.replace("        def prompt(self, plan, ids, info):",
                               "        def plan(self, request):\n"
                               "            raise host.Refusal(400, 'bad_request', 'no')\n\n"
                               "        def prompt(self, plan, ids, info):")
        self.state({"alpha": self.plugin("alpha", source=source)})
        lab = self.start()
        with self.assertRaises(FakeRefusal):
            lab.plan({})
        self.assertEqual(lab.plugins["alpha"].errors, {})            # an answer, not a failure

    def test_a_patch_or_app_plugin_is_not_hosted_and_has_no_load_error(self):
        # an entry in the state without engine/ext.py: nothing to load here, and nothing to complain about
        self.state({"alpha": self.plugin("alpha"), "packed": {"version": "1.0", "kind": "patch", "enabled": True}})
        lab = self.start()
        self.assertEqual(lab.load_errors, {})
        _, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/plugins/packed"))
        self.assertEqual((body["hosted"], body["loaded"], body["load_error"], body["hot"]), (False, False, None, False))
        _, _, status = dispatch(lab, FakeRequest("GET", "/v1/lab/status"))
        packed = [p for p in status["plugins"] if p["id"] == "packed"][0]
        self.assertEqual((packed["hosted"], packed["loaded"], packed["load_error"]), (False, False, None))

    def test_a_plugin_route_is_not_shadowed_by_the_host(self):
        self.state({"alpha": self.plugin("alpha")})
        lab = self.start()
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/hello"))[2], {"hello": "alpha"})

    def test_hot_disable_and_enable(self):
        self.state({"alpha": self.plugin("alpha")})
        lab = self.start()
        status, _, body = dispatch(lab, FakeRequest("POST", "/v1/lab/plugins/alpha/disable"))
        self.assertEqual((status, body["enabled"], body["loaded"]), (200, False, False))
        self.assertFalse(self.read_state()["plugins"]["alpha"]["enabled"])
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/hello"))[0], 404)
        status, _, body = dispatch(lab, FakeRequest("POST", "/v1/lab/plugins/alpha/enable"))
        self.assertEqual((status, body["enabled"], body["loaded"]), (200, True, True))
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/hello"))[0], 200)

    def test_a_non_hot_plugin_answers_needs_restart_and_stays_as_it_was(self):
        self.state({"alpha": self.plugin("alpha", hot=False)})
        lab = self.start()
        status, _, body = dispatch(lab, FakeRequest("POST", "/v1/lab/plugins/alpha/disable"))
        self.assertEqual((status, body["error"]["type"]), (409, "needs_restart"))
        self.assertTrue(self.read_state()["plugins"]["alpha"]["enabled"])
        self.assertIn("alpha", lab.plugins)

    def test_a_write_without_the_lab_write_rule_is_refused(self):
        self.state({"alpha": self.plugin("alpha")})
        lab = self.start()
        status, _, _ = dispatch(lab, FakeRequest("POST", "/v1/lab/plugins/alpha/disable", refuse=True))
        self.assertEqual(status, 401)
        self.assertTrue(self.read_state()["plugins"]["alpha"]["enabled"])

    def test_an_unknown_plugin_is_404(self):
        self.state({})
        lab = self.start()
        self.assertEqual(dispatch(lab, FakeRequest("POST", "/v1/lab/plugins/gamma/enable"))[0], 404)
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/plugins/gamma"))[0], 404)
        self.assertEqual(dispatch(lab, FakeRequest("GET", "/v1/lab/nothing"))[0], 404)

    def test_a_raising_plugin_route_answers_500_and_is_counted(self):
        self.state({"alpha": self.plugin("alpha")})
        lab = self.start()
        status, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/alpha/boom"))
        self.assertEqual((status, body["error"]["type"], body["error"]["plugin"]), (500, "extension_error", "alpha"))
        self.assertEqual(lab.plugins["alpha"].errors, {"route": 1})

    def test_skills_are_listed(self):
        entry = self.plugin("alpha")
        base = os.path.join(self.root, "plugins", "alpha", "skills", "alpha-tuning")
        os.makedirs(base)
        with open(os.path.join(base, "SKILL.md"), "w", encoding="utf-8") as fh:
            fh.write('---\nname: alpha-tuning\ndescription: "how to tune alpha"\n---\n\n# Alpha\n')
        self.state({"alpha": entry})
        lab = self.start()
        status, _, body = dispatch(lab, FakeRequest("GET", "/v1/lab/skills"))
        self.assertEqual(status, 200)
        self.assertEqual(body, [{"plugin": "alpha", "name": "alpha-tuning", "description": "how to tune alpha"}])


if __name__ == "__main__":
    unittest.main()
