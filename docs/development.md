# Developing Agile Rates

This application targets GNOME 51 and supports its Python 3.14 runtime only.
Develop through the Flatpak SDK to keep GTK, libadwaita, Python, Meson, and native
tooling in the same environment used to build the app. Ruff and lint CI target
Python 3.14; source changes can use features available through that version.

Use native deferred annotations without `from __future__ import annotations`,
`datetime.UTC` for UTC instants, and `datetime.fromisoformat()` directly for API
timestamps (including the `Z` suffix). For dynamic Pango markup, use the
`markup()` helper with a t-string: it preserves literal tags and escapes every
interpolated value after formatting.

## Prerequisites

Install Flatpak and Flatpak Builder, then install the GNOME 51 runtime and SDK if your system does not already have them:

```bash
flatpak install flathub org.gnome.Platform//51 org.gnome.Sdk//51
```

## Flatpak Test And Debug Loop

The development manifest builds from the local checkout and runs the Meson test suite inside the GNOME SDK sandbox:

```bash
./scripts/local-flatpak.sh
flatpak run com.nedrichards.octopusagile.Devel
```

The `octopusagile` module in `com.nedrichards.octopusagile.Devel.json` has `run-tests` enabled, so the build fails if `meson test` fails inside the Flatpak environment.

The script disables rofiles-fuse, uses a single staging location, and removes
temporary build directories on exit. See [local builds and updates](local-flatpak.md)
for the durable update repository and cleanup policy. For an installed sandbox shell:

```bash
flatpak run --user --command=sh com.nedrichards.octopusagile.Devel
```

To follow the logs, run this in a separate terminal before launching the app.

```bash
journalctl --user -f
```

To clear local app settings while debugging first-run behavior:

```bash
flatpak run --command=sh com.nedrichards.octopusagile.Devel
gsettings reset-recursively com.nedrichards.octopusagile
```

## SDK Source Checks

Run source checks inside the GNOME SDK rather than against the host Python and GTK stack. The installed development build supplies the same pinned Python dependencies used by the application; install the development-only tools into a temporary SDK path first.

Install the Ruff version pinned in `requirements-dev.txt` to reproduce CI.
`pyproject.toml` specifies the minimum supported Ruff version.

The selected preview gate `python3 -m ruff check --preview --extend-select shared-clock-mock src tests`
keeps cache freshness and retry test clocks local to the window module. Shared
process clocks remain real for unrelated workers.

CI also checks Bugbear, logging, targeted lint suppressions, and selected security
rules. During Ruff upgrades, review `python3 -m ruff check --preview src tests`
separately.

```bash
app_site="$(flatpak info --user --show-location com.nedrichards.octopusagile.Devel)/files/lib/python3.14/site-packages"
flatpak run --user --command=sh --filesystem="$PWD" --filesystem="$app_site:ro" \
  --env=OCTOPUSAGILE_APP_SITE="$app_site" --share=network org.gnome.Sdk//51
python3 -m pip install --target=/tmp/octopusagile-test-tools -r requirements-dev.txt
PYTHONPATH=/tmp/octopusagile-test-tools:$OCTOPUSAGILE_APP_SITE python3 -m compileall -q src tests
PYTHONPATH=/tmp/octopusagile-test-tools:$OCTOPUSAGILE_APP_SITE python3 -m ruff check src tests
PYTHONPATH=/tmp/octopusagile-test-tools:$OCTOPUSAGILE_APP_SITE python3 -m pytest
```

The Python minor-version directory follows the GNOME SDK and can change when the runtime is upgraded. The authoritative local build script above runs the Meson unit suite automatically without this extra setup.

The Flatpak Meson suite also runs a real GTK startup check on an isolated
Broadway display. It constructs the main window and maps Prices, Plan, and Usage
at narrow and wide sizes, using temporary settings and cache directories with
network and keyring work disabled. This check runs in the development Flatpak CI
build and catches widget construction errors that mocked unit tests cannot.

## Profiling

Install your distribution's Sysprof package, then capture a representative run of the development Flatpak. Exercise the workspace switcher, chart selection, window resizing, and usage view before closing the app so Sysprof finishes the capture.

```bash
sysprof-cli --force --gtk --speedtrack --scheduler --no-debuginfod \
  /tmp/octopusagile.syscap -- \
  flatpak run com.nedrichards.octopusagile.Devel
```

## GNOME Builder

GNOME Builder can also build and run the project through Flatpak. Open the checkout, select the `com.nedrichards.octopusagile.Devel.json` configuration for local development, then use Builder's Run action.

## Production Manifest

`com.nedrichards.octopusagile.json` builds from a pinned upstream Git commit for release-style packaging. `com.nedrichards.octopusagile.Devel.json` builds from the local checkout and is the right manifest for active development.

To build and run the pinned production manifest:

```bash
./scripts/local-flatpak.sh production
flatpak run com.nedrichards.octopusagile
```

## Continuous Integration Bundles

Every pull request and push to `main` builds the development Flatpak. The
workflow summary links directly to a 14-day artifact whose filename includes
the pull request number or built commit. These bundles install the separate
`com.nedrichards.octopusagile.Devel` application and are intended only for
testing a particular change.

After extracting the downloaded artifact, install it with:

```bash
flatpak install --user ./Agile-Rates-Devel-*.flatpak
```

Stable releases attach `x86_64` and `aarch64` bundles, plus `SHA256SUMS`, to
the corresponding GitHub release. The release workflow accepts an existing
`vX.Y.Z` tag only after the production manifest has been pinned to that exact
tag commit, and publishes the GitHub release only after both bundles build.

Install a downloaded stable bundle with:

```bash
flatpak install --user ./Agile-Rates-vX.Y.Z-x86_64.flatpak
```

GitHub bundles are fixed release snapshots rather than an update repository.
Install from Flathub when automatic application updates are desired.

See also [continuous integration](CI.md) and [maintenance and releases](maintenance.md).
