# dirhive-example

A small DirHive plugin that uses every part of the plugin interface:

| Part | What it does here |
|---|---|
| API routes | `/api/plugins/example/reports`, `/api/plugins/example/changes` |
| Job kind | `example.report` counts files and bytes per file type in a location |
| Permission | `example.reports`, given to users by an administrator (administrators have it) |
| Page | "File types" in the menu, an ES module in `static/page.js` |
| Event handler | keeps the last 200 file changes (`file.created`, `file.moved`, `file.removed`) |
| Tables | `example_reports`, `example_changes`, with Alembic migrations in `migrations/`, tracked in the table `alembic_version_example` |

Install and enable:

```bash
pip install ./examples/dirhive-example
export DIRHIVE_PLUGINS=example
dirhive migrate        # also creates the plugin's tables
dirhive plugins        # example 0.1.0: enabled (1 pages, 1 job kinds, 1 permissions)
```

Restart the API server and the worker after enabling a plugin.
