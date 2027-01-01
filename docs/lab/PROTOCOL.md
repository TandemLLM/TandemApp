# TandemLLM Lab: the plugin protocol

Draft 0.1, 2026-12-30. Written against engine-ext-v1 3.4 (`contracts/engine-ext-v1` in
TandemEngine) and the TandemApp proxy and dashboard as they are on this box. This document is also
the body of the skill `tandem-lab-plugin-authoring` and the instructions of the Lab MCP server.

A Lab plugin is an experiment or a ported paper that a user installs from the app, turns on, uses,
turns off and removes, without editing the engine by hand. The protocol exists so that a plugin
written by any harness works on a real box and can be undone exactly.

## 0. What already exists, and what it means

| piece | where | what it means for a plugin |
|-|-|-|
| Engine extension host | `server/ext.py`, contract `contracts/engine-ext-v1` (3.4) | The engine can run one extension module (`QSE_EXT=<module>`) that serves routes, reads knobs and answers hooks. A bad extension stops the engine from starting (closed start). |
| Engine checkout | the git checkout the engine's unit runs from | A plugin that changes engine internals is a patch on this checkout. |
| Engine unit | a systemd **user** unit | The app can restart it without sudo. |
| App proxy | `proxy/app.py` (standard-library HTTP), relay `proxy/live_weights.py` | App routes, the relay to the engine, roles. |
| Dashboard | a Vite bundle served from disk (`tandemapp/static.py`) | A plugin's panel is an ES module loaded at runtime from the plugin directory; no rebuild. |

## 1. Kinds of plugin

| kind | what it changes | how it loads | reload class |
|-|-|-|-|
| `app` | a panel in the dashboard, optionally app routes | the Lab page imports its ES module | `none` |
| `extension` | engine routes, knobs, hooks, health | the Lab host extension imports it inside the engine | `hot` when it only serves routes, `restart` when it has hooks or touches modules |
| `patch` | engine source files and engine env knobs | `git apply` on the engine checkout plus a systemd drop-in | `restart` |
| mixed | any combination | all of the above | the heaviest class |

A plugin must not do more than its kind says. Anything that changes engine source (an op, a kernel,
a module the engine itself loads) is a `patch`, never an `extension`. The contract says the module
the engine loads imports no engine module, and the Lab host, which is that module, does not. A
plugin that needs the engine's own objects at run time (a tensor of the loaded model, the sampler)
is a **deep extension**: the manifest says so (`engine.deep = true` with an `engine.engine_version`
pin), the Lab host imports its module inside the running engine when it is enabled, and an import
failure is a load error. Live Weights is the first.

## 2. Directory layout

```
plugins/<id>/
  lab.toml                 the manifest (section 3)
  README.md                what it is, how to use it, measured results
  CREDITS.md               paper, repository, authors, licenses
  app/panel.js             optional: an ES module registering <lab-<id>>
  app/src/, app/build.sh    optional: the panel's sources and the command that builds app/panel.js
  engine/ext.py            optional: an engine-ext-v1 module (kind extension)
  engine/*.py              optional: the plugin's own modules, imported as siblings of ext.py
  engine/<id>.patch        optional: a git patch against the engine checkout (kind patch)
  engine/env.json          optional: the engine env knobs the patch needs, a JSON object
  skills/<name>/SKILL.md   optional: how an agent tunes this plugin
  tests/                   the plugin's own tests (section 8)
```

## 3. The manifest

```toml
[plugin]
id = "packed-kv"                  # lower-kebab-case (`^[a-z0-9]+(-[a-z0-9]+)*$`), not a reserved id, equal to the directory name
name = "Packed KV cache (PhaseAttn-style)"
version = "0.1.0"                  # MAJOR.MINOR.PATCH with an optional suffix; no control character in any manifest string
summary = "2-bit KV cache for NemoChonk's sparse layers"
kind = "patch"                    # app | extension | patch | mixed
authors = ["..."]
license = "MIT"
needs = ["live-weights"]         # optional: plugins that have to be enabled before this one
homepage = "https://github.com/..."
paper = { title = "...", url = "https://arxiv.org/abs/...", authors = "...", license = "CC BY-SA 4.0" }

[engine]
ext_api = "3.4"                   # the engine-ext-v1 version it was written against (extensions)
deep = true                       # optional, extensions: the module imports the engine's own modules when enabled
engine_version = ">=0.26"         # required with deep: the engine versions it was written against
base_commit = "3c0c89d"           # the engine commit the patch applies to (patches)
models = ["nemochonk-*"]          # served model ids it supports; ["*"] for any

[reload]
class = "restart"                 # none | hot | restart
reason = "changes the KV format of the sparse MQA layers"

[state]
epoch = "packed-kv-v1"            # set when the plugin changes what a cached row means

[env]
NEMOCHONK_SMQA_KV = "phase2"      # engine env knobs the plugin needs while enabled

[ui]
element = "lab-packed-kv"         # the custom element app/panel.js registers
title = "Packed KV"

[skills]
names = ["packed-kv-tuning"]

[tests]
unit = "python3 -m pytest -q tests"
verify = "python3 tests/verify.py"   # runs against a live engine, prints ok or fail
```

## 4. Reload classes

| the plugin... | class | what the Lab does |
|-|-|-|
| only adds a dashboard panel or app routes | `none` | loads or unloads the module in the browser |
| only adds engine routes under `/v1/lab/<id>/` | `hot` | the Lab host adds or removes the routes inside the running engine |
| has hooks, knobs, models, or patches an engine module | `restart` | confirmation, restart of the engine's user unit, health poll |
| changes the KV format, the state layout or the model description | `restart` + `epoch` | as above, and cached rows are invalidated (section 6) |

There is no in-process model reload in TandemEngine today. Every `restart` reloads the model, which
takes about two minutes on the Spark. The Lab must say so before it asks for confirmation.

## 5. The engine side

### 5.1 An extension plugin (engine-ext-v1)

Module attributes: `EXT_API`, `NAME`, `VERSION`, `start(host)`. Hooks on the object `start`
returns: `health()`, `plan(request)`, `prompt(plan, ids, info)`, `supervisor(plan, event)`,
`extras(plan, point, info)`, `follow_ups(plan, outcome)`, `finish(plan, row)`, `stop()`. List
attributes: `routes`, `models`, `knobs`. A route is `{method, prefix, handler}`; `handler(request)`
returns `(status, headers, body)`; `request` has `method`, `path`, `query`, `headers`, `body`,
`peer`, `auth`, `allowed(route)`, `session_token`, `session`.

Rules that make it work:

- Prefix every route with `/v1/lab/<id>/`. The engine refuses a prefix it serves itself
  (`/v1/engine/`, `/v1/models`, `/health` and the rest of `ENGINE_PREFIXES`).
- Import the standard library only, unless the manifest sets `engine.deep = true`. Use `host.log`,
  `host.state`, `host.lock`, `host.tokenizer`, `host.metrics`, `host.engine` (the `/v1/engine/*`
  screens in process) and `host.Refusal`. A deep plugin imports the engine's modules in `start` or
  in its handlers, and pins `engine.engine_version`, because an engine change can break it.
- The host loads `engine/ext.py` as a package: the plugin's own modules in `engine/` import as
  siblings (`from . import helper` inside them, `import_module(__name__ + ".helper")` in ext.py). A
  hot disable drops them from `sys.modules`, so a later enable imports the files again.
- A plugin may name the plugins it needs (`plugin.needs`). The Lab refuses to enable it, with a 409
  that names them, while one is not enabled and loaded in the engine; the host loads a plugin after
  the ones it needs and enforces the same rule itself, whoever asks (the app, or a direct call to
  `/v1/lab/plugins/<id>/enable|disable`); and disabling or removing a needed plugin is refused
  while any plugin that needs it, directly or through another, is on, unless they all go with it
  (`cascade=true`, a plugin before the ones it needs). A deep plugin that imports another plugin's
  modules says so here.
- `plan` is the gate to the request path: `finish`, `extras` and `follow_ups` are asked only for a
  request whose `plan` the plugin answered, and one plugin alone may own `plan`. A plugin that only
  needs to hear when a request ends (a workload recorder) owns `plan` and answers with a plan of its
  own; the engine reads nothing of it but `routing`, which such a plan leaves unset.
- A write route checks `request.allowed("lab_write")` and answers the refusal when it is not allowed.
  A route may use any method; the app's relay carries DELETE, with its body, too.
- Never raise from `start`: a raise stops the engine from starting.
- A hook that raises costs that request its plugin and is counted; the request still runs.
- A plugin that only serves routes sets `HOT = True` at module level; the Lab host may then add and
  remove it without a restart.

### 5.2 The Lab host extension

The engine hosts **one** extension. The Lab host (`lab_host`, an engine-ext-v1 module) is that
extension whenever the Lab is on. It reads `~/.tandem/lab/state.json`, starts every enabled
extension plugin, merges their routes, knobs and health, and serves `/v1/lab/*` itself. Hooks are
forwarded to the plugins that define them. Each plugin's `engine/ext.py` is loaded as a package, so
the plugin's own modules import as siblings of it, and a plugin loads after the ones its manifest
says it needs.

If another extension already holds the slot (TandemApp's conductor in chat mode), the Lab host must
load that extension first and forward to it before the plugins. Until that exists, the Lab and the
conductor are exclusive: the Lab page says so and refuses to enable engine plugins while another
extension is set.

### 5.3 A patch plugin

- The patch is a `git diff` against `base_commit` of the engine checkout. New and changed text files
  only: no renames, no binary files, no symlinks or gitlinks, no file-mode changes (an executable
  bit is refused), and it carries `index` lines so git can do a three-way merge.
- **The Lab keeps a patch stack.** The engine checkout sits on a branch `lab/stack`: the engine's
  own commit plus one commit per enabled patch plugin, in enable order. Enabling applies the patch
  with a three-way merge, so two plugins may touch the same file. The Lab refuses only when the
  merge conflicts on the same lines, and then names the plugin, the file and the lines.
- **Dependencies are detected, not guessed.** Before a plugin joins the stack, the Lab checks in a
  scratch worktree that every plugin already on the stack can still be reverted with the new one
  applied. If one cannot, the new plugin is recorded as depending on it; disabling the dependency
  then asks to disable its dependants first, or offers to disable all of them.
- **A patch must not touch the shared files.** Those are the knob registries
  (`engine/models/*/knobs.py`, `engine/settings.py`), the generated reference (`docs/reference/*`),
  `NOTICE`, and the server's route dispatch (`server/app.py`). Knobs are declared in the manifest
  and set as environment variables by the Lab; routes go through the extension contract; `NOTICE`
  and the reference are regenerated by the Lab from the enabled plugins' credits and knobs. These
  are the files where two appends collide, and nothing in them needs to be per plugin.
- Env knobs go in `engine/env.json`. The Lab writes them to a systemd drop-in
  (`~/.config/systemd/user/<unit>.service.d/50-lab-<id>.conf`) and removes it on disable.
- A plugin is on by its presence, never by changing an engine default.

Tested on 2026-12-30 with the four sets of this session on upstream `main` `3c0c89d`: Live Weights
(14 commits), LoRA overlay and CoEvo routes (4), packed KV (1) and expert reduction (1) applied one
after another with three-way merges; packed KV was disabled in the middle and re-enabled; a full
revert returned the tree to `main` exactly. With `knobs.py` left in the patches, packed KV and
expert reduction conflicted on it, which is why shared files are excluded.

## 6. State and caches

A plugin that changes what a cached row means (KV format, state sections, tokenizer) sets
`[state] epoch`. The Lab bumps the engine's cache namespace on enable and on disable, so rows
written under the old meaning are never read under the new one. The packed-KV work showed why: a
gauge that did not travel with its rows decoded them wrongly after a restore.

## 7. The app side

- `app/panel.js` is an ES module. It registers a custom element (the name in `[ui] element`) that
  renders into the Lab page's slot. It imports nothing from the dashboard bundle, because it is
  loaded from outside; its styles are its own.
- The panel talks to the engine through the app: `fetch('/v1/engine/lab/<id>/...')` with the
  dashboard's credentials. The app relays `/v1/engine/lab/*` to the engine's `/v1/lab/*`.
- App-level routes that need no engine live under `/v1/dashboard/lab/<id>/` and follow the app's
  rules: same-origin for writes, a role check (`lab_write`), JSON bodies.
- The panel is loaded at runtime from `/dashboard/lab/<id>/app/panel.js`. The dashboard bundle is
  not rebuilt, so the plugin does not count against the gzip budget.
- The element may give itself a shadow root and adopt its own stylesheets into it. A panel that
  vendors the dashboard's styles does that, so the dashboard's global CSS need not reach it.
- The Lab page offers **Open full page**: the same panel element is moved into a page of its own
  (not imported again), for panels that need the width.

## 8. Proof

A plugin is not installable until all five hold:

1. **Unit tests** pass on CPU (`tests/`), with no GPU and no engine. The Lab runs `tests.unit`
   with the engine checkout (the scratch worktree with the stack applied) as the working directory,
   `TANDEM_LAB_PLUGIN_DIR` set to the plugin's directory and `TANDEM_LAB_ENGINE` set to the
   engine's base URL; a plugin's tests may import the engine's modules, a plugin's extension may
   not.
2. **Stack check**: in a scratch worktree, the patch applies with a three-way merge onto a stack
   that has every other plugin of the registry on it, and every one of them still reverts (patches).
3. **Throwaway run**: on a side engine (another port, the main engine stopped), the plugin's
   `verify` script passes and the engine's load-time self-check passes.
4. **Revert test**: after `git apply -R` and removing the drop-in, the side engine starts and
   `verify` reports the plugin absent.
5. **No leaks**: the patch and the plugin text contain no absolute home paths, LAN addresses or
   e-mail addresses of the box's owner.

`tools/lab_validate.py <plugin-dir>`, shipped with the plugin registry, checks what can be checked
from the plugin directory alone (layout, manifest, the standard-library rule, route prefixes, shared
files, skills, leaks).

## 9. Safety

- A plugin runs as the box's user inside the engine process or the app process. It gets no sudo and
  no access to files outside its own directory, the Lab state directory and the engine checkout.
- No network access at import or start time. A plugin that needs a download does it in the
  installer, before the engine starts.
- No secrets in the plugin directory; credentials come from the host's objects.
- The Lab shows the full patch and the plugin's file list before the first enable.
- Engine restarts ask for confirmation, show what is in flight and poll `/health`. If the engine
  does not come up in time, the Lab restarts it in **safe mode** (`~/.tandem/lab/safe-mode`, no
  plugins), rolls back the last change and shows the engine's last log lines.

## 10. Disable and uninstall

Disable is a three-way revert of the plugin's commit on the stack. If a later plugin depends on it,
the Lab lists the dependants and asks to disable them first, or offers to disable all of them. The
Lab then removes the drop-in, bumps the state epoch, restarts and verifies that the plugin is
absent. Uninstall is disable plus deleting the plugin directory and its skills. A revert that
conflicts leaves the stack as it was and names the plugin and the lines; the Lab never forces.

After the engine checkout is upgraded (`git pull` on the engine's own branch), every enabled
plugin is re-validated. A plugin that no longer merges is disabled with a message naming the file;
its commit stays in the Lab's history so nothing is lost.

## 11. The registry

`TandemLLM/TandemPlugins` holds the Lab registry under `lab/`: `lab/index.json` (id, name, version,
kind, reload class, summary, authors, license, homepage, paper, `reviewed`) and
`lab/plugins/<id>/`. (The `plugins/` folder of that repository is TandemApp's plugin-v1 plugins,
another kind; a Lab plugin is never put there.) The Lab page's "Install from
GitHub" takes a repository URL, with an optional branch and subdirectory, clones it into
`~/.tandem/lab/plugins/<id>/`, validates it (8.1, 8.2, 8.5) and only then offers Enable. While the
repository is being set up, the registry lives in `lab/registry/` of this work root with the same
layout; `reviewed: true` means a second reviewer has run the acceptance checks on that version.

## 12. Skills

`skills/<name>/SKILL.md` with front matter (`name`, `description`) and the steps an agent follows
to tune the plugin: the knobs, what to measure, what a good result looks like, what not to change.
The Lab lists them and can copy them into a harness's skill directory.

## 13. Author checklist

- [ ] `lab.toml` complete; kind and reload class match what the plugin does
- [ ] routes under `/v1/lab/<id>/`; writes check `allowed("lab_write")`
- [ ] standard library only in `engine/ext.py`, unless `engine.deep = true` pins `engine.engine_version`
- [ ] the patch merges onto a stack with the other plugins, touches no shared file (section 5.3),
      adds no binary
- [ ] `[state] epoch` set if a cached row changes meaning
- [ ] unit tests, `verify` script, revert test
- [ ] README with measured results; CREDITS with paper, authors and licenses
- [ ] leak scan clean

## 14. The first three plugins (worked examples from this session)

| id | kind | reload | what it is |
|-|-|-|-|
| `packed-kv` | — | — | not a plugin: it is [TandemEngine #198](https://github.com/TandemLLM/TandemEngine/pull/198), a default feature everyone gets; the manifest in section 3 uses it only as an example |
| `expert-reduction` | patch | restart | the one-commit patch; env `NEMOCHONK_MOE_TOPK`, `NEMOCHONK_MOE_ALPHA` |
| `lora-overlay` | patch + extension + app | restart for the code, hot for the adapters | the LoRA overlay patch, the adapter routes, the panel |
| `live-weights` | mixed: a deep extension and a panel | hot | the surgery room: edit the weights of the running model in place, with backups, compare and a self-rewrite addon |
