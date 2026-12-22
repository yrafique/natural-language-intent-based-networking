# Service digests

One short YAML file per service, listing the config paths, types and required
values the model needs. The full SR OS model is about 20 MB, far too large for a
prompt.

The six files here were written by hand. To build one from the real model instead:

```bash
export PYTHONPATH=src
python -c "from core.yang_fetch import fetch_nokia_bundle as f; f('25.10')"
python -m tools.yang_distill --search-path cache/yang/nokia --module nokia-conf \
  --root /nokia-conf:configure/router/isis --vendor nokia --service isis \
  --os-version 25.10 --out cache/facets/nokia/isis.yaml
```

The first command downloads Nokia's published model from
[nokia/7x50_YangModels](https://github.com/nokia/7x50_YangModels) into `cache/`,
which git ignores. `fetch_modules()` in the same file reads it from your own router
over NETCONF instead. Models are not redistributed here.

| Field | Meaning |
|---|---|
| `root` | Top of the config subtree |
| `required_params`, `optional_params` | Values the model should extract |
| `leaves`, `nested` | Allowed paths and types |
| `anti_patterns` | Common mistakes to avoid |

The pipeline looks here first, then in `cache/facets/`.
