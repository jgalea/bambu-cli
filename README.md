<div align="center">

# bambu

[![License](https://img.shields.io/badge/LICENSE-MIT-5C9E31?style=for-the-badge)](LICENSE)
[![Python](https://img.shields.io/badge/PYTHON-3.9%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org)
[![Built by](https://img.shields.io/badge/BUILT%20BY-JGALEA-8A2BE2?style=for-the-badge&logo=github&logoColor=white)](https://github.com/jgalea)

**Manage your Bambu Lab cloud account from the terminal: filament library, printers, print history and MakerWorld collections, plus model search across MakerWorld and Printables.**

</div>

A single Python file with no dependencies, for macOS. It talks to the unofficial api.bambulab.com API, so endpoints can change without notice.

## Install

    git clone https://github.com/jgalea/bambu-cli
    ln -s "$PWD/bambu-cli/bambu" /usr/local/bin/bambu

## Login

Code login works from any shell, including non-interactive ones:

    bambu login --email you@example.com --send-code
    bambu login --email you@example.com --code 123456

In a terminal, `bambu login --email you@example.com` asks for your password instead. The token lasts about a year and is stored in the macOS Keychain under `bambu-cli`.

## Commands

    bambu whoami
    bambu filament list [--json]
    bambu filament catalog [--all]
    bambu filament add "PLA Basic" "Jade White" [--weight 1000] [--qty 2] [--note ...] [--dry-run]
    bambu filament set <id> [--weight 640] [--color Red] [--note ...]
    bambu printers [--json]
    bambu ams [--printer NAME] [--host ADDRESS] [--ca-file FILE | --fingerprint SHA256] [--timeout 30] [--json]
    bambu history [--limit 20] [--json]
    bambu collections [--json]
    bambu search phone stand [--site makerworld|printables] [--limit 10] [--json]
    bambu mw info <model-link|id> [--json]
    bambu mw profiles <model-link|id> [--json]
    bambu mw download <model-link|id> [--profile ID] [--raw] [--out DIR] [--json]
    bambu mw comments <model-link|id> [--profile ID] [--limit 10] [--json]

`search` needs no login. It queries each site's own search and shows likes, downloads and a link per model.

`ams` lists every AMS slot and external spool on the printer: material, colour, remaining filament when the spool reports it, and which nozzle it feeds. It reads one status report over the printer's local MQTT connection, using the access code from your account, and only subscribes. It finds the printer with an SSDP query on the local network and remembers its address in `~/.config/bambu-cli/printers.json`. Before the access code is sent, the printer's certificate must chain to Bambu's printer CA (the `printer.cer` Bambu Studio ships, or `--ca-file`) and name the serial from your account; otherwise nothing is sent. Without the CA, pass `--host` with `--fingerprint`, the SHA-256 of a printer certificate you've confirmed. `--report FILE` (or `-` for stdin) parses a saved status report instead.

The `mw` commands read MakerWorld through the same API its web app uses, with your account token. Links work as copied from the browser, including `#profileId-N`.

- `mw info`: title, designer, licence, likes, makes, downloads, tags, a description summary, listed hardware, and every print profile with its printer, plates, time, grams and filament.
- `mw profiles`: just the profile table.
- `mw download`: saves a profile's 3MF as `<model-slug>--<profile-id>.3mf` in `~/Downloads/makerworld/`. The profile is the one in the link, else `--profile`, else the designer's default. `--raw` fetches the raw model files instead, when the designer published them.
- `mw comments`: recent comments, plus the ratings of one profile (the link's, else `--profile`, else the default).

Requests are spaced about a second apart and back off on HTTP 429. MakerWorld sometimes demands a robot check (HTTP 418), usually on downloads. The CLI never tries to pass it: it stops and tells you to open makerworld.com in a browser while logged in, pass the check, and retry (or run `bambu login` again).

The filament library is the same one Bambu Studio's and Bambu Handy's Filament Manager show. `filament add` takes Bambu's colour names when Bambu Studio is installed, since it reads them from Studio's colour table; otherwise pass a hex colour like `#FF6A13`.

## API notes

- Spools live at `/v1/design-user-service/my/filament/v2`. `POST` creates one spool and `PUT` replaces a whole record, `id` included. A create needs `createType` (`"manual"`), `filamentVendor`, `filamentType`, `filamentName`, `filamentId`, `isSupport`, `color` (`#RRGGBBAA`) and `colorType` (an integer, `0` for single colour). `netWeight` is the grams left and `totalNetWeight` the full spool.
- The filament catalogue is at `GET /v1/design-user-service/filament/config`.
- MakerWorld search is `GET /v1/search-service/select/design2?keyword=...`; Printables search is the `searchPrints2` query on its public GraphQL API.
- MakerWorld: `GET /v1/design-service/design/<id>` (model and its profiles, called instances), `GET /v1/comment-service/comment?designId=<id>`, `GET /v1/comment-service/rating?instanceId=<id>` and `GET /v1/design-service/instance/<profile id>/f3mf?type=download` (a signed 3MF link, which needs the token).
- `PUT` and `GET` need only the `Authorization: Bearer <token>` header.

## Tests

    python3 -m unittest discover -s tests

The endpoint reference that made this possible is [OpenBambuAPI](https://github.com/Doridian/OpenBambuAPI).
