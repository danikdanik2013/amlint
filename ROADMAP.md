# Roadmap

Where amlint is going after 0.9.0, release by release. This is a plan, not a promise: items
can move between releases or drop out. Want to work on one? Open an issue first, so two
people don't build the same thing.

Last updated: 2026-12-29.

## 1.0: a stable contract

1.0 is less about new features and more about a promise not to break what works.

- **Stable without a major release:** check codes (renamed only with an alias), the JSON and
  SARIF output (with a published JSON Schema), exit codes, and the formats of `.amlint.yml`
  and of the tests file.
- **JSON Schemas for `.amlint.yml` and the tests file in SchemaStore**, so
  yaml-language-server completes and checks them.
- **Written policies:** which Alertmanager versions are supported, and how long a deprecated
  check code or flag keeps working.
- **Python API, or not:** either document `lint()`, `load_input()` and `Router` as public, or
  say amlint is CLI only.
- **Supply chain:** a signed Docker image (cosign), an SBOM, and multi-arch images.
- **Distribution:** Homebrew core instead of the tap, and conda-forge.
- **Docs per version** (mike), and the `Development Status :: 5 - Production/Stable`
  classifier.
- **Quiet on real configs:** run amlint on dozens of public configs (Helm charts,
  kube-prometheus) and fix the noise before the release.
