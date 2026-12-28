# Writing a DirHive plugin

A plugin is a Python package that adds API routes, menu pages, background job kinds,
permissions, event handlers and tables of its own. The core stays small; features that
only some installations need belong in plugins. `examples/dirhive-example` uses every
part described here and is the best place to start.

Plugins run in the same process as DirHive. They are trusted code, installed and enabled
by the administrator; there is no sandbox. A well-behaved plugin:

- reaches files only through the storage adapters (`dirhive.storage.adapter_for(location)`),
  never with paths of its own, so it cannot follow links or leave a location;
- checks access in every route with the core's helpers (`principal`, `load_location`,
  `require_permission`) and writes an audit record (`audit`) for every change;
- runs anything slow as a job, not in a request or an event handler.

## Finding and enabling plugins

DirHive finds installed plugins through the `dirhive.plugins` entry point group and loads
only those named in `DIRHIVE_PLUGINS` (comma separated; `*` loads every installed one):

```toml
[project.entry-points."dirhive.plugins"]
example = "dirhive_example:plugin"
```

The entry point's name must be the plugin's `name`; a plugin that calls itself something
else is not loaded.

```bash
pip install ./examples/dirhive-example   # the example, from a clone of the DirHive repository
export DIRHIVE_PLUGINS=example
dirhive migrate     # creates or upgrades the plugin's tables too
dirhive plugins     # shows what is installed and enabled
```

Restart the API server and the worker after changing the list. A plugin that fails to
import, declares an incompatible DirHive version, or raises in `setup` is skipped and
logged; the rest of DirHive keeps working.

## The plugin object

```python
class ExamplePlugin:
    name = "example"                  # [a-z][a-z0-9_]{1,31}, the prefix of everything it adds
    version = "0.1.0"
    requires = ">=0.1.0.dev0,<0.2"    # DirHive versions it works with (PEP 440)
    title = {"en": "Example", "zh": "示例"}

    def setup(self, ctx): ...

plugin = ExamplePlugin()
```

`setup(ctx)` gets a `PluginContext`:

| Call | What it does |
|---|---|
| `ctx.add_router(router, public=False)` | Serves a FastAPI `APIRouter` under `/api/plugins/<name>`. Its routes need a signed-in user, and from a browser the CSRF header for changes, like core routes; get the user with `Depends(principal)`. `public=True` leaves signing in to the plugin (for webhooks, say). The core error format applies. |
| `ctx.add_job(kind, handler, resumable=False, can_retry=None, access=None)` | Registers the job kind `<name>.<kind>`. Handlers get a `JobContext` (`progress`, `check_cancelled`, `checkpoint`, `sessions`) like core jobs. Returns the full name for `enqueue`. `access(params)` says what a job with these parameters needs, as a list of `(location_id, "read" \| "write" \| "manage")`: a queued job whose starter (`created_by`) no longer has that when a worker takes it is not run (it fails with `not run: ...`), and whoever has it can retry the job. Without `access`, the starter must still be able to see the job's `location_id`, and only administrators can retry a failed or cancelled job; with `can_retry(session, user, job)` returning true, so can its starter or a manager of its location. Check there that the user may still do what the job does: a retry runs it again. Jobs queued with no `created_by` are the server's own and always run. |
| `ctx.add_permission(perm, description)` | Declares `<name>.<perm>`. Administrators give it to users in Users → Edit; administrators have every permission. Check it with `Depends(require_permission("<name>.<perm>"))`. |
| `ctx.set_static(folder)` | Serves the folder at `/plugins/<name>/`. |
| `ctx.add_page(id, title, module, icon=, permission=)` | Adds a menu entry under Plugins. `module` is a file in the static folder (see below). With `permission`, only users who have it see the page. |
| `ctx.set_migrations(versions_folder, metadata)` | Alembic revisions for the plugin's tables, tracked in their own table `alembic_version_<name>`. `dirhive migrate` runs them. Name the tables `<name>_...`. |
| `ctx.on(event, handler)` | Calls `handler(event, data)` after a change (see Events). |
| `ctx.settings` | `DIRHIVE_PLUGIN_<NAME>_<KEY>` environment variables, as `{"key": "value"}`. Those of an installed plugin whose name starts with this one's and `_` (`s3_backup` for `s3`) are left out. |
| `ctx.sessions` | A database session factory for event handlers (`with ctx.sessions() as s:`). |

## Pages

A page is an ES module that exports `mount(element, host)`. DirHive imports it from the
plugin's static folder when the user opens the page and calls `mount` with an empty
element. Return a function to be called when the user leaves the page.

`host` has:

| Name | |
|---|---|
| `api.get(path, query)`, `api.post(path, body)`, `put`, `patch`, `del` | Calls `/api<path>` with the user's session and CSRF token; throws an error with `code` and `message` on failure. |
| `locale` | `"en"` or `"zh"`; the page is mounted again when it changes. |
| `user`, `locations` | The signed-in user and the locations they can see (with `access`). |
| `notify(text, kind)` | A toast; `kind` is `info`, `success` or `error`. |
| `followJob(id, onUpdate)` | Polls a job until it finishes; returns a function that stops it. |
| `t(text)` | Picks the current language from `{"en": ..., "zh": ...}`. |

The page is served from the same origin under DirHive's Content Security Policy
(`default-src 'self'`): no inline scripts, `eval`, CDNs or outside fonts. Build the page
with DOM calls and `textContent`; do not put server data into `innerHTML`. These core CSS
classes are kept stable for plugins: `topbar`, `content`, `stack`, `section-title`, `btn`,
`btn-primary`, `btn-ghost`, `input`, `select`, `table-wrap`, `table`, `num`, `badge`,
`muted`, `faint`, `hint`, `empty`, `error-text`.

## Events

Sent after the change is saved, in the process that made it: the API server for requests,
the worker for jobs (the API server when a job is cancelled before it started). Handlers run in that thread, so keep them short; a handler that
raises is logged and ignored.

| Event | Data |
|---|---|
| `file.created` | `location_id`, `path`, `kind`, `user_id` (upload, new folder, restore, copy) |
| `file.moved` | `location_id`, `path`, `to`, `to_location_id`, `user_id` |
| `file.removed` | `location_id`, `path`, `user_id`, `trashed` |
| `job.finished` | `job_id`, `kind`, `state`, `location_id` (also for jobs given up on because their worker stopped responding) |

Changes made outside DirHive are found by the indexer and do not send events.

## Compatibility

Until DirHive 1.0, the plugin interface may change between minor versions; declare the
range you tested with in `requires`. What is documented on this page is the interface;
anything else in `dirhive.*` is internal and may change in any release.
