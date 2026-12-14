# ByteSloth Plugins Registry

Official community & optional plugin registry for **ByteSloth v2.0+**.

- **Live Registry URL:** `https://raw.githubusercontent.com/lomosapience/bytesloth-plugins/main/registry.json`
- **Built-in Core Plugins** (shipped in `lomosapience/bytesloth`): `core_hoodie`, `weather_outfits`, `celebrations`, `system_vitals`.
- **Optional Registry Plugins** (hosted here): `fc_barcelona`, `biathlon`, `jewish_holidays`, `swedish_fika`, `homelab_ops`, `weekend_dj`.

---

## Plugin Directory Structure

Every plugin lives in its own self-contained folder under `plugins/<plugin_id>/`:

```text
plugins/<plugin_id>/
├── plugin.yaml        # Metadata (SemVer version, min_core_version, priority, sprites, settings)
├── provider.py        # Subclasses BasePlugin from app.core.plugin_base
└── sprites/           # 4-frame 1-bit (mode="1") 100x102 portrait PNG loops
    └── <emotion>/
        ├── frame_0.png
        ├── frame_1.png
        ├── frame_2.png
        └── frame_3.png
```

### Required `plugin.yaml` Fields

```yaml
id: my_plugin
name: My Plugin
version: "1.0.0"           # Strict SemVer (MAJOR.MINOR.PATCH)
min_core_version: "2.0.0"  # Minimum compatible ByteSloth core version
description: Short one-line summary shown in the ByteSloth Plugin Hub.
changelog: Initial v1.0.0 release for ByteSloth v2.0+.
enabled: true
priority: 60               # 1..100
ttl_seconds: 900
persona_hint: >
  Short English guidance for the ByteSloth AI Brain.
sprites:
  idle: "Close-up cyber-sloth description."
settings: []
```

---

## Versioning & Automatic Packaging (GitHub Actions)

Whenever you add a new plugin or bump a plugin's SemVer `version` and `changelog` in `plugins/<plugin_id>/plugin.yaml` and push to `main`, `.github/workflows/build-registry.yml` automatically:

1. Validates every `plugins/*/plugin.yaml`, `provider.py`, and 1-bit sprite asset.
2. Packages each plugin deterministically into `dist/<plugin_id>-<version>.zip` and computes its `sha256`.
3. Regenerates `registry.json` at the repository root with raw GitHub download URLs, `preview_sprite_url`, `version`, `min_core_version`, and `changelog`.
4. Commits the updated `dist/*.zip` archives and `registry.json` back to `main` with `[skip ci]`.

### Local Validation & Build

```bash
pip install pyyaml pillow
python scripts/build_registry.py
```

All plugins, metadata, and generated character captions MUST be strictly in **English**.
