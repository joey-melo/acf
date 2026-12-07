# Agent Containment Facility

ACF runs coding agents in separate Docker sandboxes, managed through a terminal
dashboard. Each sandbox has persistent files, its own network policy, and optional
browser, desktop, and file services. Agents can work freely inside their container
without mounting your host's home directory, checkout, or Docker socket. ACF
supports Codex, Claude Code, OpenRouter, and GLM.

## Setup

You need **Python 3.11+** and a running **Docker CLI and daemon** on macOS or Linux.
Use Docker Desktop on macOS or Docker Engine on Linux. No host Node.js, tmux, or
third-party Python packages are required.

1. Clone the repository:

   ```sh
   git clone https://github.com/joey-melo/acf.git
   cd acf
   ```

2. Sign in to the provider you want to use:

   ```sh
   ./acf login codex       # Or: ./acf login claude
   ```

   Skip login if you will supply an API key in the sandbox setup menu.

3. Open the dashboard:

   ```sh
   ./acf
   ```

4. Press `n`, enter a sandbox name such as `demo`, review or change its settings,
   and choose **Continue**. The first image build can take several minutes.
5. Select the sandbox and press `x` for Codex, `c` for Claude Code, or Enter for
   a shell. OpenRouter (`o`) and GLM (`g`) require their corresponding API keys.

To use `acf` from any directory, run `./install.sh` and open a new terminal.
The installer adds a link to this checkout under `~/.local/bin`; keep the checkout
in place. You can also continue using `./acf` without installing it.

## Everyday use

| Key | Action |
| --- | --- |
| `n` | Create a sandbox |
| Enter | Open its persistent shell |
| `x` / `c` / `o` / `g` | Open an agent session |
| `v` | Manage services and open their addresses |
| `s` / `r` | Start or stop / restart |
| `u` | Sync instructions, skills, credentials, and runtime updates |
| `m` | Settings, file import/export, logs, and other actions |
| `?` / `q` | Help / quit |

Detach with **Ctrl-b, then d** to return to the dashboard. Closing the terminal
leaves the session running. Stopping or restarting a sandbox ends its processes
but preserves files in `/workspace`, home directories, and `/opt/acf-tools`.
**Apply settings** also preserves those volumes but replaces the container's OS
layer. **Delete** removes the sandbox and its volumes, so back up important files.

## Configuration and resources

ACF creates its settings and state under `~/.local/share/acf`; set `ACF_HOME` to
use another directory. Edit its `config.toml` for creation defaults, or copy
[`config.example.toml`](config.example.toml) to `config.toml` in this checkout to
override them locally. The dashboard can customize settings for each sandbox.
Keep credentials in private configuration files, never in versioned examples.

Put shared instructions and skills in the checkout's `AGENTS.md`, `prompts/`, and
`skills/`. The optional [examples](examples/README.md) explain how to add your
own resources. Press `u` to sync changes, then start a fresh agent session to
load updated instructions. [Runtime notes](src/acf/runtime/README.md) describe
the included services and tools.

Browser, Desktop, and Files pages have no password. Services publish on all host
interfaces by default; set `network.bind = "127.0.0.1"` for local-only access, or
restrict access with your host firewall. Docker containers share a kernel; use a
disposable VM or dedicated host for hostile workloads.

## Development

Run the unit tests without Docker:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
