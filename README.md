# workspace-mcp

Shared, versioned memory for AI agents and the people they work with. Knowledge lives as markdown in git
repos ("stores"). This service puts one MCP server in front of them, so any MCP client (Claude Code, Copilot,
Cursor, an internal agent) can search, read and edit that knowledge, and every change stays reviewable and
reversible:

- **Agents search before they act and write back what they learn.** That covers facts, current state and why,
  gotchas, runbooks and decisions, so the next agent, on another machine next month, starts from it.
- **Every edit is a git commit by the person behind it.** Trailers record the client and the agent task (the
  *run*), so one bad task can be undone as a unit.
- **The rules agents must follow live in the stores.** Each store has a handbook that only reviewed pull requests
  can change. The service copies their `## Must` sections into its MCP instructions, so every client gets them on
  connect.
- **People keep using git.** They browse on GitHub, review proposals as pull requests, and clone a store to grep
  it.

It's one small Python process: the MCP SDK, git, and SQLite full-text search. It needs no database, and its
volume is only a cache that git can rebuild.

```
 agents & people ──► MCP gateway ──► workspace-mcp ──► store repos (GitHub / GHES)
 (MCP clients)       who may call     search · read ·    kw-<team>-workspace   written by the service
                     which tools      edit · undo        kw-<source>-docs      mirrors, written by sync jobs
```

## How it's used

### By agents

| Tool | What it does |
|---|---|
| `stores` | Lists the stores: kind (workspace or mirror), whether it's writable, protected folders, size, purpose, and its rules pages |
| `search` | Ranked keyword search with one hit per page. Pages that contain every query word rank first, rare words weigh most, and each hit says which query words it `matched` and which it is `missing`. Filters by store, folder, frontmatter fields (a value, a list, a date range), change date and `links_to` (backlinks, from relative links and `[[wikilinks]]`). With filters and no words, it looks a page up by a field such as an ID or alias |
| `read` | A whole page, one section (`heading=`) or lines (`lines='40-80'`), with a `revision` |
| `list` | Files under a folder, with titles, sizes and dates |
| `edit` | Replaces exact text, given the revision you read. `edits=[...]` applies several changes as one commit; `append=` adds lines at the end of a page or section, needs no read and never conflicts; `unappend=` removes what one of your appends added, with no revision or path |
| `create`, `delete` | Adds or removes a page; `create` with `files=[...]` adds up to 500 pages in one commit |
| `history` | Recent commits by page, author or run |
| `revert` | Undoes commits or a whole run as one new commit |
| `reviews` | What agents asked people to look at, and open proposals; `done=` marks a request reviewed |

- **Runs:** an agent passes a short `run` label on its first write and gets back a run ID (`label~abc123`). It
  passes that ID on its later writes, so `revert run=<ID>` undoes the whole task.
- **Conflicts:** an edit made against an out-of-date revision is merged with the changes made since (a three-way
  merge), and refused only when they changed the same lines or lines next to them (two entries added at the
  same spot included); then the agent re-reads and redoes it. To add to a log or table, `append=` needs no read
  and never conflicts; it lists the lines already there that look like the agent's (`similar`: a shared
  identifier or most words; given the revision the agent read, only among those added since). If one repeats
  the agent's line, the agent keeps that earliest copy and removes its own with `unappend=`, which
  follows the line wherever it now sits (git blame) and never conflicts. An agent's own back-to-back edits to one page are allowed.
- **Proposals:** protected pages (the handbook, the rules) can't be edited directly. Sending the same `edit`,
  `create` or `delete` with `propose=true` puts the change on a `propose/<run>` branch and opens a pull request
  for the store's owners. Without a GitHub App, it returns the link that opens one. All proposals in one run
  share a branch, so they land in one pull request.
- **Refused for everyone:** writes that look like secrets (keys, tokens, passwords), and writes to mirrors and
  archived stores.
- **Review requests:** changes apply at once and are undone, not reviewed first. When one needs a person's
  eyes, the agent passes `review="<what to check>"` on `create` or `edit`. The request covers the agent's run and
  gets a link to its changes; `reviews` lists it until someone marks it done.
- **Links for people:** `read`, search hits and writes return `url`, a permalink to the page at that revision (at
  the section's heading, or with the lines marked), and `url_latest` on the branch; `history` and `revert` link
  each commit. The agent pastes the link and the person reads the rendered page there. The other way round,
  `read` and `edit` take `url=`: a link a person pasted (with `#heading` or `#L40-L80`) or `store:path#Heading`.

### By people

- **Browse and review in GitHub.** History, blame and diffs are ordinary git. Agents give you links to the exact
  section or lines they mean. To ask for a change, paste a link to the spot (or `store:path#Heading`) and say
  what to change. Proposals arrive as pull requests,
  with CODEOWNERS naming the reviewers.
- **See what agents want you to look at:** `python -m workspace.cli reviews --store S` lists open review
  requests (who, what to check, a link to the changes, the pages) and open proposals.
  `reviews --store S --done KEY` closes one, recorded as you.
- **Undo without an MCP client:** `python -m workspace.cli runs --store S` lists recent runs, and
  `python -m workspace.cli revert --store S --run ID` undoes one.
- **Garden:** `python -m workspace.cli garden <clone>` lists pages over the size budget, stale `verified` dates,
  missing titles, broken links, and `[[wikilinks]]` that match no page title, alias or file name.
- **Move an existing wiki in:** `python -m workspace.cli import export.zip --store S --into wiki --map
  last_verified=verified --drop id,slug,permalink --dry-run` reports what it would do: folder pages it moves to
  `<folder>/index.md`, block syntax the store won't render (`:::` blocks, `{{macros}}`, embeds), files it skips,
  and pages it holds back because they look like they hold a secret. Without `--dry-run` it creates the pages as
  one run, 200 pages per commit (`--batch`); `revert --run` undoes the import. Frontmatter dates become
  `YYYY-MM-DD`. Then run `garden`.
- **Owners change protected pages by merging a pull request.** That covers `store.yaml`, `handbook/` and the rules
  pages.

### A store

A store is a git repo of markdown with a `store.yaml` at the root. A new workspace store starts from
[`provision/store-template/`](provision/store-template):

```
store.yaml                    kind, purpose, which pages hold the rules, protected folders, search settings
handbook/start-here.md        page conventions; its '## Must' section is served to every agent
handbook/operating-rules.md   how to act on the systems the store covers; '## Must' served too
CODEOWNERS                    who reviews proposals and handbook changes
<anything>/*.md               the knowledge: one page per system, decision or runbook, with frontmatter
```

A **mirror** is a read-only store that a sync job fills from somewhere else (docs in another repo, a backlog).
Agents search it beside the workspaces but can't write to it.

## Quick start (local, about 5 minutes)

1. Make a store from the template:

   ```sh
   git init -q --bare --initial-branch=main /tmp/kb/team.git
   git clone -q /tmp/kb/team.git /tmp/kb/seed && cp -r provision/store-template/. /tmp/kb/seed/
   git -C /tmp/kb/seed add -A && git -C /tmp/kb/seed commit -qm "New store" && git -C /tmp/kb/seed push -q origin HEAD:main
   ```

2. Build the image and run it as you, so it can push to the repo in your folder. Its data (clones and search
   index) goes on a Docker volume, not a folder on your machine: see [the data volume](#the-data-volume). A new
   volume belongs to the image's user, so give it to yours first (`nocopy` stops Docker from copying the image's
   ownership back onto the empty volume at the next start). (On Docker Desktop, bind mounts look owned by
   root inside the container; the image's git config trusts repos under `/kb` and `/data` for that reason, so
   keep local remotes under `/kb`.)

   ```sh
   docker build -t workspace-mcp .
   docker volume create kb-data
   docker run --rm --user 0 -v kb-data:/data:nocopy --entrypoint chown workspace-mcp "$(id -u):$(id -g)" /data
   docker run -d --name kb --init -p 127.0.0.1:8080:8080 --user "$(id -u):$(id -g)" \
     -v /tmp/kb:/kb -v kb-data:/data:nocopy \
     -e WS_STORES="team=file:///kb/team.git" -e WS_TOKEN_ME="$(openssl rand -hex 24 | tee /tmp/kb/token)" \
     workspace-mcp
   ```

3. Check it, then connect a client:

   ```sh
   WS_URL=http://127.0.0.1:8080/mcp WS_TOKEN=$(cat /tmp/kb/token) python -m workspace.cli check --write
   claude mcp add --transport http knowledge http://127.0.0.1:8080/mcp --header "Authorization: Bearer $(cat /tmp/kb/token)"
   ```

   (`workspace.cli` needs `pip install -r requirements.txt`.)

## Your own instance (personal knowledge)

A person's own notes belong in their own instance, not a shared one. It needs one repo (a private GitHub repo, or
a bare repo on disk), no container, no port, no token and no GitHub App: the MCP client starts it over stdio, and
git uses your own credentials (your SSH key or credential helper).

```sh
git clone https://github.com/<org>/workspace-mcp ~/workspace-mcp
git init -q --bare --initial-branch=main ~/notes.git     # or create a private repo on GitHub
git clone -q ~/notes.git /tmp/notes-seed && cp -r ~/workspace-mcp/provision/store-template/. /tmp/notes-seed/
git -C /tmp/notes-seed add -A && git -C /tmp/notes-seed commit -qm "New store" && git -C /tmp/notes-seed push -q origin HEAD:main
claude mcp add my-notes -- uv run -q --directory ~/workspace-mcp --no-project --with-requirements requirements.txt \
  python -m workspace.server --stdio --store me=$HOME/notes.git
```

Other clients take the same command and arguments in their MCP config (Copilot CLI: a `"type": "local"` server
in `~/.copilot/mcp-config.json`). Writes are authored as you: your git `user.name` and `user.email`, or `WS_USER` (and
`WS_USER_EMAIL`) if set. Clones and the index go
in `WS_DATA` (default `~/.local/share/workspace-mcp`); give each
instance its own. To check one: `python -m workspace.cli check --write --stdio "<the command above>"`.

Several small instances side by side are fine: a team's shared one over HTTP and your own over stdio, each
connected to your client under its own name.

## Deploying

**Image.** CI publishes `ghcr.io/palmergw/workspace-mcp` on every push to `main` (tags `main` and
`sha-<commit>`) and on version tags (`2.9.0`, `latest`). Pin a digest in production. You can also build the
`Dockerfile` yourself: Python 3.13 Alpine, git and the MCP SDK, run as uid 65534.

**Shape.** Run one container per instance, with a volume on `/data` and port 8080 behind your reverse proxy and
MCP gateway. [`examples/docker-compose.yml`](examples/docker-compose.yml) is a complete starting point. Keep
`init: true`, so git's helper processes are reaped. Run exactly one process per data volume (a lock enforces
this). To scale, shard stores across instances.

**The data volume.** Put `/data` on a Docker-managed volume (`docker volume create`, or a named volume in
compose), never a host folder (bind mount) on Docker Desktop for Windows or macOS. It holds the clones and the
search index, which git and SQLite read and write file by file, and Docker Desktop passes a host folder through a
slow file share. Measured on one store of about 16,000 pages: on a Windows bind mount the first sync took 15
minutes and calls took 1.4 to 33 s; on a volume, 14 s and about 0.3 s. The volume is only a cache that git can
rebuild, so it needs no backup. A new volume belongs to the image's user (uid 65534). The service runs as that
user by default, so it just works. If you run it with `--user`, give the volume to that user first, and mount it
with `nocopy` (compose: `volume: {nocopy: true}`), because while the volume is empty Docker copies the image's
ownership back onto it at every start:
`docker run --rm --user 0 -v kb-data:/data:nocopy --entrypoint chown <image> <uid>:<gid> /data`. Otherwise the
service stops at start with "/data is not writable by uid N".

**Access.** The service is not an access boundary. An MCP gateway in front of it decides who may connect and
which tools each caller may use; a read-only role, for example, gets `stores`, `search`, `read`, `list` and
`history`. Every caller the service accepts sees every store it serves. An audience that needs different
content gets its own instance behind its own gateway route. The service uses identity only for attribution. It
takes identity from the first of these that is configured:

| Way in | Configure | Identity |
|---|---|---|
| A gateway-signed JWT (LiteLLM `mcp_jwt_signer`) | `WS_JWT_JWKS_URL`, `WS_JWT_ISSUER`, `WS_JWT_AUDIENCE` | the `sub` claim (`WS_JWT_USER_CLAIM`) |
| A gateway token plus a user header | `WS_GATEWAY_TOKEN_<NAME>` | the `X-Workspace-User` header |
| Direct bearer tokens (small setups, service accounts) | `WS_TOKEN_<NAME>` | `<name>` |
| Caller files: direct tokens added and revoked without a redeploy | `callers/<name>.yaml` (`token_sha256`) in the registry, or `WS_CALLERS` | `<name>` |

**Git access.** Use a GitHub App for an organisation. Install it once on the org with Contents and Pull requests
read/write, and set `WS_GITHUB_APP_ID`, `WS_GITHUB_APP_KEY_B64`, and on GHES `WS_GITHUB_API_URL`. With the App,
store URLs are `https://`, new repos need no keys, and proposals open their own pull requests. A small setup can
use one deploy key per repo over ssh instead (`WS_GIT_SSH_KEY_B64[_<STORE>]`).

**Stores.** List the stores in `WS_STORES` (`name=url[#branch];...`), or point `WS_REGISTRY` at a registry repo
with one `stores/<name>.yaml` per store. The service rereads the registry every sync, so adding a store needs no
deploy. [`provision/`](provision) holds the job that creates each registered repo from the template and sets its
ruleset, CODEOWNERS and team access. Run it in CI on the registry repo; see
[`provision/registry-example/`](provision/registry-example).

**After a deploy**, run `python -m workspace.cli check` (add `--write` for the write path) and monitor
`/healthz`. It fails when the instance serves no stores, a push is failing, or a store, the registry or the
caller files haven't loaded for 5 minutes (`WS_HEALTH_MAX_AGE`).
`/status` (JSON) and `/metrics` (Prometheus) say which.

**Upgrades and rollback.** Deploy the new image. On first start the service updates or rebuilds its search index
from git, which takes seconds. To roll back, deploy the previous image. If the index schema changed, also delete
`/data/index/`.

Full configuration, `store.yaml` and registry formats, the LiteLLM setup, monitoring, scaling and runbooks
(removing a leaked secret from history, rotating the App key) are in [docs/operations.md](docs/operations.md).

## Developing

```sh
uv run --no-project --with-requirements requirements-dev.txt python -m pytest -q   # ~30 s; or plain `pytest -q`
WS_SLOW=1 ...                                                                        # + 30,000-file index test
tests/quickstart.sh [desktop]          # the quick start as written, in Docker (desktop: mounts owned by another uid)
```

The service runs on Linux (the image, or a server) or macOS; on Windows, run it in Docker or WSL. Its clients,
and the people writing pages, can be on any OS: what they send (CRLF pages and text, a BOM, `notes\page.md`
paths) is tested on Linux like everything else. A test that hangs fails after 5 minutes.
Without Python and git locally, run the tests in a container:

```sh
docker run --rm -v "${PWD}:/src:ro" -w /src -e PYTHONDONTWRITEBYTECODE=1 python:3.13-alpine sh -c "apk add -q git && pip install -q --root-user-action=ignore -r requirements-dev.txt && python -m pytest -q -p no:cacheprovider tests"
```

| Path | Contents |
|---|---|
| `workspace/server.py` | MCP tools, HTTP endpoints, configuration (`from_env`) |
| `workspace/__main__.py` | `python -m workspace`, as the image runs it (search processes skip it) |
| `workspace/store.py` | git, edits, proposals, secret scan, search index |
| `workspace/auth.py` | callers: JWT, gateway header, direct token |
| `workspace/registry.py` | the store registry, GitHub App tokens and pull requests |
| `workspace/cli.py` | `runs`, `history`, `revert`, `garden`, `check` |
| `provision/` | repo provisioning job, store template, example registry |
| `bench/` | search speed and ranking-comparison tools (not in the image) |

Tests use local bare repos as the remote and need only git. CI runs them, the slow test and an image build on
every push.

## Status

Version 2.0.0 (see [CHANGELOG.md](CHANGELOG.md)). Version 1 has run as a single-team pilot since 2026-11. It hasn't run at
organisation scale: before relying on it there, measure the large-store threshold and search quality with a
pilot team.
