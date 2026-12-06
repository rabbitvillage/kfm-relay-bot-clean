# kfm-relay-bot — Telegram relay bots with an owner-only monitor group

A fork of the customer-service relay bot template ("kf-relay-bot") turned into a
different product:

- Each **employee** is paired with one relay bot. Customers message the bot privately;
  the bot forwards each message to the employee **in the employee's own private chat
  with the bot**. When the employee replies to a customer message, the bot copies the
  reply to the customer, so customers never see the employee's account.
- Every message in both directions is also copied to a private **monitor group** that
  only the owner and chosen admins are in, one forum topic per employee. Employees see
  no trace of this copy.
- Optionally (off by default) the owner can answer a customer directly from the monitor
  group with `/say …` (`OWNER_REPLY_ENABLED=1`).

## Architecture

| Component | What it does | Who touches it |
| --- | --- | --- |
| Relay bots (`bot.py`, many) | Customer ⇄ employee relay, plus monitor-group copies | Customers, employees |
| Manager bot (`manager.py`, one) | Owner-only console: add / re-key / disable bots, issue one-time pairing links for employees, swap employees, audit log | Owner only |
| Supervisor (`supervisor.py`) | Starts one process per relay bot and restarts it when needed | Nobody (background) |
| Daily archive (`archive.py`) | Packs each day's transcripts into a `.tar` file and prunes old ones | Nobody (background) |
| `botctl` / `botctl.py` | Developer CLI: store tokens, list, check | Developer |
| `query.py` | Read-only queries against a bot's SQLite database | Developer |
| `deploy.sh` | Builds a Docker image on a remote host over SSH and swaps containers with automatic rollback | Developer |

Each bot keeps its own SQLite database under `bots/<slot>/data`. Tokens live only in
`bots/<slot>/token` and `manager/token` (both git-ignored).

## Requirements

- Python 3 (tested with 3.14, the version used by the Docker image)
- `python-telegram-bot[rate-limiter]` and `python-dotenv` (see `requirements.txt`)
- Docker on the target host if you use `deploy.sh`

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

./botctl manager                 # paste the manager bot token (input is hidden)
cp shared.env.example shared.env # then fill in OWNER_IDS etc.
```

The owner then finishes the setup inside Telegram (enable Bot Management Mode, create
the monitor group with topics, add the manager bot as admin). See
[Docs/owner-guide.md](Docs/owner-guide.md).

### Shared settings (`shared.env`)

All settings are optional; see the comments in `shared.env.example`.

| Variable | Description |
| --- | --- |
| `UPDATE_MODE` | How updates are received. Only `polling` is supported. |
| `OWNER_IDS` | Comma-separated numeric Telegram user IDs of owners. |
| `MAX_BOTS` | Maximum number of relay bots (including disabled ones). |
| `WELCOME_TEXT` | Greeting shown to customers on `/start`; `\n` for new lines. |
| `VERIFY_ENABLED` | `1` = first-time customers must pass an emoji check. |
| `FLOOD_MAX_MESSAGES` / `FLOOD_WINDOW_SECONDS` | Per-customer flood limit. |
| `STAFF_CHAT_ID` | Optional: lock the monitor group to one chat ID (starts with `-100`). |
| `OWNER_REPLY_ENABLED` | `1` = owners may reply to customers from the monitor group with `/say`. Default `0`. |
| `ARCHIVE_KEEP_DAYS` | Days to keep daily transcript archives (`0` = keep forever). |
| `TIMEZONE` | Time zone for logs, queries and the archive day boundary. |

### Environment variables (see `.env.example`)

| Variable | Used by | Description |
| --- | --- | --- |
| `DEPLOY_HOST` | `deploy.sh` | SSH host (alias from `~/.ssh/config`) to deploy to. Defaults to the placeholder `your-server`. |
| `BOTS_DIR`, `MANAGER_DIR`, `ARCHIVE_DIR` | runtime | Data folders (the Docker image sets them to `/app/...`). |
| `SHARED_ENV` | runtime | Path of the shared settings file. |
| `BOT_DIR` | `bot.py`, `query.py` | Folder of a single relay bot (set by the supervisor). |

## Running

```bash
.venv/bin/python supervisor.py   # all relay bots
.venv/bin/python manager.py      # the manager bot
```

Or deploy with Docker to a host you control:

```bash
export DEPLOY_HOST=my-ssh-alias
./deploy.sh            # build, test, swap containers (auto rollback on failure)
./deploy.sh --status   # read-only status
```

Images, containers and the remote folder use the `kfm-` prefix, so this edition can run
next to the original template on the same host. The remote data folder defaults to
`/srv/<image-name>`; edit `REMOTE_DIR` in `deploy.sh` to change it.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -t .   # functional tests (offline, fake Telegram/Docker/SSH)
.venv/bin/python -m unittest discover -s meta-tests   # checks on the tests and repo rules themselves
```

## Documentation

- [Docs/owner-guide.md](Docs/owner-guide.md) — owner manual (Traditional Chinese)
- [Docs/plans/monitor-edition-plan.md](Docs/plans/monitor-edition-plan.md) — design plan of this edition
- [Docs/FR/ACTIVE.md](Docs/FR/ACTIVE.md) — feature refinement records; [Docs/FR/INHERITED-kf.md](Docs/FR/INHERITED-kf.md) — records inherited from the original template
- [Docs/glossary.md](Docs/glossary.md) — glossary and Telegram API notes
- [Docs/custom-queries/README.md](Docs/custom-queries/README.md) — ready-made status / data queries

## License

MIT — see [LICENSE](LICENSE).

---

## 繁體中文說明

這是從「客服中轉機器人模板」分出的監督版：

- 一位**員工**配一隻機器人。客戶私訊機器人，機器人把訊息轉到**員工自己和機器人的私訊**；員工對客戶的訊息按「回覆」，
  機器人就把內容複製給客戶，客戶看不到員工的帳號。
- 雙向的每一則訊息都另送一份到只有業主與管理員的**監督群組**（一位員工一個話題），員工那一端不會露出任何痕跡。
- 業主插話（在監督群組用 `/say` 回覆客戶）做好了，但預設關閉（`OWNER_REPLY_ENABLED=0`）。

架設：`./botctl manager` 放入管理機器人金鑰 → 複製 `shared.env.example` 為 `shared.env` 並填 `OWNER_IDS`『業主名單』→
設定環境變數 `DEPLOY_HOST`『部署主機的 SSH 名稱』後執行 `./deploy.sh`。業主在 Telegram 裡的開通步驟見
[Docs/owner-guide.md](Docs/owner-guide.md)。授權：MIT。
