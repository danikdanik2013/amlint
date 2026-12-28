# Publishing the VS Code extension

Nothing publishes the extension automatically. The `VS Code extension` workflow only builds
the `.vsix` and keeps it as a workflow artifact. Two more workflows publish it, one to the
Marketplace and one to Open VSX, and only when a maintainer starts them. Neither needs a
stored token. These are the steps for a maintainer.

## Before the first release

1. amlint 0.6.0, the first release with `amlint lsp`, is on PyPI. The extension's README
   and error message ask for it.
2. The publisher is `dpyly`: https://marketplace.visualstudio.com/manage/publishers/dpyly.
   `publisher` in `package.json` must match it, or the Marketplace rejects the package.
3. For the Marketplace, once: let the workflow publish. On
   https://marketplace.visualstudio.com/manage/publishers/dpyly, open the
   **Trusted Publishing** tab, expand **Create**, fill in the fields and select **Create**:

   | Field | Value |
   |---|---|
   | Policy name | `amlint VS Code extension` (any name) |
   | Repository owner | `danikdanik2013` |
   | Repository | `amlint` |
   | Workflow | `vscode-marketplace.yml` (the file name, without a path) |
   | Environment | `marketplace` |

   To check the policy without publishing anything, run the workflow while `version` in
   `package.json` is already on the Marketplace. It should fail in the last step with
   `dpyly.amlint v<version> already exists`: `vsce` asks for that only after the Marketplace
   accepted the workflow. If it says `Marketplace OIDC token exchange failed` instead, compare
   the policy's fields with this table first.
4. The icon is `images/icon.png`, drawn by `images/make_icon.py` (standard library only). To
   change it, edit the script and run `python3 make_icon.py` in `images/`.
5. For Open VSX (VSCodium, Cursor, Gitpod), once: sign in on https://open-vsx.org with
   GitHub, sign its publisher agreement, create an access token in your profile settings,
   and create the `dpyly` namespace (it must match `publisher`):

   ```bash
   npx ovsx create-namespace dpyly -p <open-vsx-token>
   ```

   The first version has to be published with the token. After that the workflow needs none:
   on https://open-vsx.org/user-settings/trusted-publishers, register it as the trusted
   publisher of `dpyly.amlint`: owner `danikdanik2013`, repository `amlint`, workflow
   `vscode-openvsx.yml`, environment `openvsx`.

## Each release

1. Bump `version` in `package.json` and add a section to `CHANGELOG.md` in this folder.
2. Build and check the package:

   ```bash
   cd editors/vscode
   npm ci
   npm run package          # writes amlint-<version>.vsix
   code --install-extension amlint-<version>.vsix   # try it in your own VS Code
   ```

3. Merge it to `main`. Then run the **Publish VS Code extension to the Marketplace** workflow
   (Actions → Run workflow) on `main`. It tests, packages and publishes as the trusted
   publisher, without a stored token. If it can't, upload the `.vsix` from step 2 by hand on
   https://marketplace.visualstudio.com/manage/publishers/dpyly.

4. Publish the same version to Open VSX: run the **Publish VS Code extension to Open VSX**
   workflow (Actions → Run workflow) on `main`. It tests, packages and publishes as the
   trusted publisher, without a stored token. From your own machine instead:
   `npx ovsx publish amlint-<version>.vsix -p <open-vsx-token>`.

## Why the workflows are started by hand

A new amlint release doesn't need a new extension release: the extension runs whatever
amlint is installed. Publish the extension only when its own code or its page (`README.md`)
changes. VS Code then updates it for everyone on its own.

Don't trigger publishing with a tag that starts with `v`: `publish.yml` publishes amlint to
PyPI on every `v*` tag.

## How the Marketplace trusts the workflow

`vsce publish --oidc` asks GitHub for an identity token, which names this repository, the
workflow file and the environment. The Marketplace compares it with the policy from
"Before the first release" and answers with a credential that is valid for 15 minutes.

- **Keep `@vscode/vsce` at 4.1.0 or newer.** 4.0.0 accepts `--oidc` too, but hides it from
  `--help` and sends the token in an older form.
- **`--oidc` works only in GitHub Actions.** On your own machine it stops with
  `No supported OIDC provider was detected`.
- **Don't go back to a personal access token.** The Marketplace needs a global one
  (organization **All accessible organizations**), and Azure DevOps retires those on
  January 27, 2027 (postponed from December 1, 2026).
- **Microsoft Entra ID** (`vsce publish --azure-credential`) works without a stored token
  too, but it needs an Azure subscription and a managed identity. There is no reason to set
  it up for GitHub Actions.

Microsoft's guide:
https://code.visualstudio.com/api/working-with-extensions/publishing-extension#secure-automated-publishing-to-visual-studio-marketplace
