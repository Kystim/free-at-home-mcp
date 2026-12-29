# free-at-home-mcp

MCP server that lets an AI assistant read and change the whole configuration of a Busch-Jaeger/ABB
free@home system: timer programs, logics, scenes, groups, links, rooms, device parameters, users and
backups. It talks directly to the System Access Point (SysAP) in your network. No cloud and no browser.

The official local API cannot change the configuration. This project uses the internal interface of the
SysAP's web app instead.

> [!WARNING]
> **Unofficial.** Not made, supported or approved by ABB or Busch-Jaeger. "free@home", "ABB" and
> "Busch-Jaeger" are trademarks of their owners.
>
> **At your own risk.** The interface is undocumented. Wrong changes can break your configuration or a
> device. The server can also delete, restore and restart, and nothing of that is switched off by
> default. Make a backup and download it, and let your MCP client ask before every changing tool.
>
> **Tested with one system only**, firmware 3.5.3. What was tested: [COVERAGE.md](COVERAGE.md).

## Setup

Needs Python 3.12 or newer.

1. Get the code and install it:

   ```sh
   git clone https://github.com/Kystim/free-at-home-mcp
   cd free-at-home-mcp
   python3 -m venv .venv
   .venv/bin/pip install .
   ```

2. Create a user for the server in the free@home web app. The role "config" is enough for almost
   everything. Log in once with it to set its password.

3. Create the login file and fill in address, user and password:

   ```sh
   mkdir -p ~/.config/free-at-home-mcp
   cp example.env ~/.config/free-at-home-mcp/freeathome.env
   chmod 600 ~/.config/free-at-home-mcp/freeathome.env
   ```

   Another place is possible with the environment variable `FAH_ENV_FILE`.

4. Optional: names of devices and parameters in your language. They come from your own SysAP, because
   they belong to its maker and are not part of this project. Without them you get English names.

   ```sh
   .venv/bin/free-at-home-fetch-names de
   ```

   Languages: cs, da, de, en, es, fi, fr, it, nb, nl, pl, pt, sv, tr, zh.

5. Add the server to your MCP client:

   ```json
   {
     "mcpServers": {
       "freeathome": {"command": "/path/to/free-at-home-mcp/.venv/bin/free-at-home-mcp"}
     }
   }
   ```

Then ask for `status`.

## Use

- Read with `show`, `list_devices`, `get_device`, `find_parameters`. To change a timer program, logic,
  scene or group: read it with `show`, edit the result, save it with its id.
- The named changing tools only show a preview unless `apply=true` (`create_backup` runs at once). They
  need a backup from the last 26 hours, read back the result, and return a `change_id` for `undo`.
  Not everything can be undone; the preview and the result say so.
- Every other internal call is in `list_calls` and runs with `call_read`, `call_write` or `call_danger`.
  These run at once, without preview and undo.
- Changes stop when the SysAP runs another firmware than 3.5.3. Reading still works. To allow them, set
  `FAH_FIRMWARE=<version>` in the login file.
- `installer=true` logs in with the installer account, if you put one into the login file. Few functions
  need it.

## Privacy and security

- The SysAP offers this interface only without TLS. The password itself is never sent, but the
  configuration crosses your network unencrypted. Use it only in a network you trust.
- What the tools return goes to your AI provider: names of rooms, devices and users, your habits in timer
  programs. Known secrets are masked.
- Next to the login file the server keeps `freeathome-changes.jsonl` (all changes) and
  `freeathome-files/` (saved logs, snapshots, backups). Backups contain passwords. Do not publish them.

## Files

In `src/free_at_home_mcp`: `server.py` tools, `actions.py` checks and steps of every change,
`changes.py` preview, log and undo, `model.py` and `views.py` project XML to readable data, `events.py`
live changes, `sysap.py` login and calls, `secure.py` encrypted channel for some calls, `calls.tsv` all
calls with arguments, `fetch_names.py` translated names.

Tests run offline against a fake SysAP: `python -m unittest discover tests`

## Credits

Much of what is known about the protocol comes from
[jheling/freeathome](https://github.com/jheling/freeathome) and
[alexzaak/freeathome-mcp](https://github.com/alexzaak/freeathome-mcp). No code was copied from them.

## License

[MIT](LICENSE)
