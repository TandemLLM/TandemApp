# Lab interface (shared by the app's Lab module and the engine's Lab host)

Draft 0.1, 2026-12-30. Both sides are built against this file. `LAB-PROTOCOL.md` says what a plugin
is; this file says how the two programs talk.

## Directory

`TANDEM_LAB_DIR`, default `~/.tandem/lab`:

```
state.json            what is installed and enabled (schema below)
config.json           the app's Lab settings: engine_repo, engine_unit, backend_id
safe-mode             a file; when it exists the engine's Lab host loads no plugin
audit.log             one JSON object per line: ts, actor, action, id, version, outcome
plugins/<id>/         an installed plugin (the layout of LAB-PROTOCOL.md section 2)
```

`state.json`:

```json
{
  "version": 1,
  "epoch": "default",
  "plugins": {
    "expert-reduction": {
      "version": "0.1.0",
      "kind": "patch",
      "reload": "restart",
      "enabled": true,
      "installed_at": "2026-12-30T14:00:00Z",
      "source": "https://github.com/TandemLLM/TandemPlugins",
      "stack_commit": "a1b2c3d",
      "files": ["engine/models/nemochonk/describe.py"],
      "requires": []
    }
  }
}
```

Only the app writes `state.json`. The engine's Lab host reads it at start and on every `/v1/lab/*`
request, and writes it only for a hot enable or disable, under a file lock.

## Engine routes (served by the Lab host extension, under `/v1/lab`)

| method | path | answer |
|-|-|-|
| GET | `/v1/lab/status` | `{"lab": "<version>", "ext_api": "3.4", "safe_mode": false, "plugins": [{"id", "version", "kind", "reload", "enabled", "loaded", "routes": [...], "errors": {...}, "health": {...}}]}` |
| GET | `/v1/lab/plugins/<id>` | one plugin's entry, or 404 |
| POST | `/v1/lab/plugins/<id>/enable` | `{"enabled": true}` for a hot plugin; 409 `needs_restart` for any other |
| POST | `/v1/lab/plugins/<id>/disable` | `{"enabled": false}` for a hot plugin; 409 `needs_restart` for any other |
| GET | `/v1/lab/skills` | `[{"plugin", "name", "description"}]` from the installed plugins' `skills/*/SKILL.md` |

A plugin's own routes live under `/v1/lab/<id>/…`. Every write checks `request.allowed("lab_write")`.

## App routes (the proxy)

Management, under `/v1/dashboard/lab` (reads need the dashboard rule, writes `lab_write` and a
same-origin request):

| method | path | what it does |
|-|-|-|
| GET | `/v1/dashboard/lab/plugins` | installed plugins with their state, kind, reload class, files, requirements |
| GET | `/v1/dashboard/lab/plugins/<id>` | description: manifest, README, credits, paper, skills, audit lines |
| GET | `/v1/dashboard/lab/registry` | the registry index (`index.json`), fetched and cached |
| POST | `/v1/dashboard/lab/install` | `{url, ref?, subdir?}`: clone, validate (protocol section 8.1, 8.2, 8.5), install disabled |
| POST | `/v1/dashboard/lab/plugins/<id>/enable` | `{confirm_restart?: bool}`: enable; a restart class asks first and refuses without `confirm_restart` |
| POST | `/v1/dashboard/lab/plugins/<id>/disable` | `{confirm_restart?: bool, cascade?: bool}` |
| DELETE | `/v1/dashboard/lab/plugins/<id>` | uninstall (disable first) |
| GET | `/v1/dashboard/lab/engine` | the engine's `/v1/lab/status`, or why it is unreachable |
| POST | `/v1/dashboard/lab/config` | `{engine_repo, engine_unit, backend_id}`: validated and saved |

`lab_write` is the app's `trust` permission (admin and owner); viewers and operators get 403. In
the engine the same name is the engine's own access rule: the admin bearer token when one is set.

The refusals a page has to handle:

- `409 needs_confirmation`: `{"error": {"type": "needs_confirmation", "message", "plugin",
  "reload", "confirm_restart": true, "in_flight": {"requests": n}}}`; the page shows the message and
  asks.
- `409 needs_dependants`: `{"error": {"type": "needs_dependants", "message", "plugin",
  "dependants": [...]}}`; the page offers to disable the dependants too, which is
  `{"cascade": true}` on the disable request.

The Lab keeps `stack.json` beside `state.json` for its own bookkeeping (the order of the stack,
each plugin's commit, its files and what it requires). A hot plugin needs a restart when the Lab
host is off, because the engine's `/v1/lab/*` is not there to load it into.

Relay: `/v1/engine/lab/*` goes to the engine's `/v1/lab/*`, like the live-weights relay (same-origin
for writes, the dashboard's credentials).

Static: `/dashboard/lab/<id>/app/<file>` is served from `plugins/<id>/app/`, nothing else.

## What "enable" does, by reload class

Enabling a plugin runs no plugin code. On request (`POST /v1/dashboard/lab/plugins/<id>/tests`) the
Lab runs a plugin's `tests.unit`, and its `tests.verify` when the plugin is enabled, in a scratch
worktree of the engine checkout with `TANDEM_LAB_PLUGIN_DIR` set to the plugin's directory and
`TANDEM_LAB_ENGINE` set to the engine's base URL, in a plain environment that carries none of the
app's own variables.

The Lab host is switched on by two things in the engine checkout: the line `QSE_EXT=lab_host` in
the engine-mode branch of `ops/serve.env` (or `run/ops/serve.env` in an installed tree; the start
script clears the variable there, so a
systemd environment does not reach the engine), and `lab_host.py` in the checkout root. Both are
restored byte for byte when the Lab is off. In chat mode the conductor holds the extension slot, so
the Lab host cannot be used there.

`lab_host.py` comes from the first of these that exists: `TANDEM_LAB_HOST_SRC`, the Lab directory,
the app's own directory, `<app>/lab/host/lab_host.py`, and the `lab/host/lab_host.py` two or one
level above the app. A copy already in the engine checkout is left alone. The host loads a plugin's
`engine/ext.py` as a package, so the plugin's own modules in `engine/` import as siblings of it.

- `none`: write `state.json`; the panel is loaded by the Lab page.
- `hot`: write `state.json`, then `POST /v1/engine/lab/plugins/<id>/enable`.
- `restart`:
  1. refuse without `confirm_restart`, and say what is in flight on the engine;
  2. patch plugins: apply the patch onto the engine checkout's `lab/stack` branch with a three-way
     merge, after checking that every plugin already on the stack still reverts (a scratch
     worktree); write the systemd drop-in with the plugin's env knobs; bump `epoch`;
  3. `systemctl --user daemon-reload`, then `systemctl --user restart <engine_unit>`;
  4. poll the backend's `/health` for up to 240 s;
  5. if it does not come up: write `safe-mode`, restart again, poll 240 s, then revert the last
     change (the patch and the drop-in), remove `safe-mode`, restart, and report the engine's last
     log lines;
  6. ask the engine's `/v1/lab/status` whether the plugin is loaded, and write an audit line.

Disable is the same in reverse (revert the patch commit, remove the drop-in, bump `epoch`, restart,
verify absent); a plugin that other enabled plugins depend on is not disabled until they are.

## The page

`#/lab` in the dashboard. It lists installed plugins, a detail view (description, links, paper and
credits, skills, files, audit), "Install from GitHub", the registry list, and the engine's Lab
status. A plugin's panel is loaded with `import('/dashboard/lab/<id>/app/panel.js')` and placed in
a slot; the panel is unloaded (element removed, module cache dropped where the browser allows) when
the plugin is disabled.
