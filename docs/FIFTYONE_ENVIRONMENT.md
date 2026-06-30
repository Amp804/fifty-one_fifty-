# FiftyOne Environment

FiftyOne Python executable inspected:

```text
G:\Programs\fiftyone\venv\Scripts\python.exe
```

The virtual environment and installed package were treated as read-only.

## Version and Location

| item | value |
| --- | --- |
| Python executable | `G:\Programs\fiftyone\venv\Scripts\python.exe` |
| Python version | `3.11.9 (tags/v3.11.9:de54cf5, Apr 2 2024, 10:12:12) [MSC v.1938 64 bit (AMD64)]` |
| `sys.prefix` | `G:\Programs\fiftyone\venv` |
| FiftyOne version | `1.17.0` |
| FiftyOne package file | `G:\Programs\fiftyone\venv\Lib\site-packages\fiftyone\__init__.py` |
| FiftyOne package directory | `G:\Programs\fiftyone\venv\Lib\site-packages\fiftyone` |

## Plugin Paths

Observed configuration:

| source | value |
| --- | --- |
| `fo.config.plugins_dir` | `C:\Users\ajone\fiftyone\__plugins__` |
| `fo.config.plugins_cache_enabled` | `False` |
| `fiftyone.plugins.core.list_plugins()` | `[]` |

No installed user plugins were returned by `list_plugins()` during this inspection.

## API Availability

| module / symbol | available |
| --- | --- |
| `fiftyone.operators` | yes |
| `fiftyone.operators.Operator` | yes |
| `fiftyone.operators.OperatorConfig` | yes |
| `fiftyone.operators.Panel` | yes |
| `fiftyone.operators.PanelConfig` | yes |
| `fiftyone.operators.ExecutionContext` | yes |
| `fiftyone.operators.types` | yes |
| `fiftyone.plugins` | yes |
| `fiftyone.plugins.PluginContext` | yes |
| `fiftyone.plugins.PluginDefinition` | yes |
| `fiftyone.plugins.list_plugins` | yes |
| `fiftyone.plugins.core` | yes |
| `fiftyone.plugins.contexts` | no |

Conclusion: the documented Operator and Panel APIs exist in the installed FiftyOne 1.17.0 package. A read-only plugin milestone is feasible after the local API read surfaces exist.

## Phase 1 Guidance

- Do not patch, upgrade, reinstall, or delete anything under `G:\Programs\fiftyone\venv`.
- Treat FiftyOne as a visual client and cache layer.
- Keep authoritative reads and future writes behind the local API.
- Start with read-only panels/operators only after the service contract is reviewed.
- Do not put irreversible library business logic inside the plugin.
