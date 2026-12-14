# Operating workspace-mcp

How to run and configure the service and look after it. For what it is and how to deploy it, see the
[README](../README.md).

## Access model

**The service is not an access boundary.** An MCP gateway in front of it decides who may reach the service and
which tools each caller may use. Every caller the service accepts sees every store it serves. Neither git
permissions nor paths inside a repo decide who sees what.

- **A narrower audience gets its own instance.** Run a second instance (`WS_INSTANCE`, its own data volume) with
  its own stores, behind its own gateway route, and have the gateway grant that route only to that audience.
- **Network-restrict the service** so only the gateway can reach it. A direct token is for small setups and
  service accounts, such as a gardener agent.
- **What the service refuses applies to every caller**, because it protects the knowledge, not a caller's rights:
  - writes to mirrors (only their sync job writes them) and to archived stores;
  - direct changes to protected pages: `store.yaml`, the folders it lists under `protected` (default
    `handbook/`), and the conventions and rules pages it names. These change by pull request: an owner's, or an
    agent's `propose=true`;
  - writes that look like secrets (private keys, cloud and SaaS tokens, JWTs, URLs with a password, long
    high-entropy values assigned to a password or key, and connection-string passwords next to a server or host);
  - symlinked paths.
- **Identity is for attribution.** It becomes the commit author and the `Client:`, `Via:` and `Run:` trailers:

| Way in | Config | Who the caller is | May set `X-Agent-Run` |
|---|---|---|---|
| Gateway-signed JWT | `WS_JWT_JWKS_URL`, `WS_JWT_ISSUER`, `WS_JWT_AUDIENCE`, `WS_JWT_USER_CLAIM` (default `sub`) | the user claim. The client comes from `client_id`, `azp` or `appid`, else `X-Workspace-Client` | yes |
| Gateway token + header | `WS_GATEWAY_TOKEN_<NAME>`; `WS_USER_HEADER` (default `x-workspace-user`), `WS_CLIENT_HEADER` | the header the gateway sets (`[\w.@+-]{1,128}`) | yes |
| Direct token | `WS_TOKEN_<NAME>` | `<name>` | no: the service issues run IDs from the `run` label |
| Caller file | `callers/<name>.yaml` in the registry, or a folder named by `WS_CALLERS` | `<name>` | no |

**Adding and removing people without a redeploy (direct tokens).** A caller file holds the sha256 of that
person's token, never the token: `token_sha256: <64 hex>` (optional `note:`). Make the token and its hash with
`t=$(openssl rand -hex 24); echo "$t"; printf %s "$t" | sha256sum`; give the person the token, commit the hash.
Audit lines are unchanged.

When changes take effect:

| Change | Takes effect | Where it shows |
|---|---|---|
| Add a caller file (or a registry entry) | At the next sync: up to one `WS_SYNC_SECONDS` (60 s by default) after the commit | The caller's calls succeed; `/status` counts it |
| Delete a caller file (revoke) | At the next sync, the same: the token keeps working until then. To cut someone off at once, also revoke the token at the gateway, or restart the service | Calls with that token are refused (401) |
| A caller file or the registry breaks (doesn't parse, or holds anything but `name`, `token_sha256` and `note`) | Never: the reload stops and the last good set stays in force, so nobody gains or loses access | `/status` (`auth.callers_error`, `registry.error`) at once; the log at once; `/healthz` fails only once the last good load is older than `WS_HEALTH_MAX_AGE` (5 minutes by default), so a fix within 5 minutes never alerts |
| Fix the broken file | At the next sync | `/healthz` passes again |

### Behind LiteLLM

LiteLLM's `mcp_jwt_signer` guardrail signs every upstream MCP call with a short-lived RS256 JWT, and publishes
its keys at `/.well-known/jwks.json`.

```yaml
# LiteLLM config.yaml
mcp_servers:
  knowledge:
    url: https://knowledge.internal.example/mcp
    transport: http
    extra_headers: [x-agent-run]          # let harnesses pass a run ID through
guardrails:
  - guardrail_name: mcp-jwt-signer
    litellm_params: {guardrail: mcp_jwt_signer, mode: pre_mcp_call, default_on: true,
                     issuer: "https://litellm.internal.example", audience: "knowledge-mcp", ttl_seconds: 300}
```

```sh
# workspace-mcp
WS_JWT_JWKS_URL=https://litellm.internal.example/.well-known/jwks.json
WS_JWT_ISSUER=https://litellm.internal.example
WS_JWT_AUDIENCE=knowledge-mcp
WS_JWT_USER_CLAIM=sub          # LiteLLM puts the end user here
```

Use LiteLLM's MCP access groups and tool permissions to choose which users and teams may use the `knowledge`
server, and which of its tools.

## Configuration

Environment variables (`from_env` in `workspace/server.py` has the full list):

| Variable | Default | Meaning |
|---|---|---|
| `WS_DATA` | `/data` | Clones, search index (`index/index.sqlite`), git HOME, known_hosts, instance lock |
| `WS_REGISTRY` | none | Store registry: a git URL (`url#branch`) or a path; reread every sync |
| `WS_STORES` | none | `name=url[#branch];…` for deployments without a registry |
| `WS_INSTANCE` | `default` (`personal` with `--stdio`) | Two jobs: the instance's name, shown to agents in the instructions and `stores` so a client connected to several servers can tell them apart; and the registry filter, so it serves only registry entries whose `instance` equals it (an entry without one is `default`). Renaming an instance therefore means changing its registry entries too. An instance that ends up with no stores fails `/healthz` and logs why |
| `WS_GITHUB_APP_ID`, `WS_GITHUB_APP_KEY_B64`, `WS_GITHUB_API_URL` | none | git over https with App installation tokens (GHES: `https://host/api/v3`). The App needs Contents and Pull requests: read and write |
| `WS_GIT_SSH_KEY_B64[_<STORE>]` | none | git over ssh with a deploy key |
| `WS_ALLOWED_HOSTS` | localhost | Host headers accepted (DNS-rebinding protection): set it to the public host name |
| `WS_SYNC_SECONDS` | 60 | Pull interval |
| `WS_HEALTH_MAX_AGE` | max(300, 5×sync) | Seconds without a good sync before `/healthz` fails |
| `WS_GC_HOURS` | 24 | `git gc` interval per clone (automatic maintenance is off) |
| `WS_SEARCH_WORKERS` | CPUs, at most 8 (0 with `--stdio`) | Processes that run searches, so searches from several agents run at once. Started as searches overlap and then kept; each one's memory grows with the index (see [Capacity and scaling](#capacity-and-scaling)), and they share the index file's page cache. `0` runs each search in its request's thread, one at a time. Start the service as `python -m workspace` (the image does) so they don't load the MCP server |
| `WS_MAX_CHARS` | 18000 | Cap on a `read` result, in bytes of its JSON with any rules it carries. Keep it below the smallest tool-result limit of your clients: Copilot CLI moves a result over 20,480 bytes to a temp file and shows its model a 500-character preview. A read past the cap stops early and says which `lines=` to read next |
| `WS_MAX_CHARS_CLIENT` | none | Per-client caps, `client=bytes,…`, e.g. `copilot=12000,claude-code=40000`. The first entry that is part of the caller's client name (MCP `clientInfo.name`, or the gateway's client header; case ignored) wins. The audit log's `client` field shows the names your clients send |
| `WS_MUST_MAX_CHARS` | 1500 | Cap on one `## Must` section |
| `WS_INSTRUCTIONS_MAX_CHARS` | 12000 | Cap on the whole instruction text; stores past it are summarised |
| `WS_RULES_DELIVERY` | `both` | Where stores' rules reach agents: `instructions`, `first-call` (in a tool result) or `both`. See [Server instructions](#server-instructions) |
| `WS_TOOLS` | `all` | `read` offers only `stores`, `search`, `read` and `list` (and drops the writing part of the instructions): for deployments or agents that never write. Clients that load tool schemas up front pay for them on every turn: about 3,800 tokens for all tools, 1,900 for `read` (Claude Code, schemas loaded up front; about 700 and 400 where it defers them) |
| `WS_LARGE_FILES` | 2000 | File count from which `stores` calls a store large (a placeholder; calibrate it) |

### store.yaml (in each store repo; changed by pull request)

```yaml
kind: workspace                  # or mirror
writer: workspace-mcp
purpose: "one line: what the store covers"   # scopes its operating rules
conventions: handbook/start-here.md      # its '## Must' section is served to agents; the page is protected
rules: handbook/operating-rules.md       # same
protected: [handbook/]           # folders (end in /) and pages that change only by pull request
page_budget_kb: 20               # writes past it return a warning
logs: ['journal/*']              # pages whose lines are entries (also: frontmatter type: log, *-log.md);
                                 # appends there are never offered as duplicates
instructions: full               # full | summary (default: full if searched by default)
secret_scan:                     # false turns the scan off; true (the default) runs the built-in rules
  patterns: ['\bACME-[0-9]{8}\b']   # the store's own extra regexes, on top of the built-in ones
search:
  default: true                  # searched when the caller names no stores
  exclude: ['bench/*']           # never indexed (still readable)
  demote: {paths: ['*-log.md'], where: {status: [retired, archived]}}   # listed after every other hit
  meta_fields: [tags, aliases, owner, system]                 # frontmatter fields matched by search
```

The older `access:` block (read/write lists of identities) is ignored. Each folder under its `access.paths` is
treated as protected.

### Server instructions

On connect, every client gets one instruction text: how to use the tools, then one block per store. A `full`
store's block holds its purpose and the verbatim `## Must` sections of its conventions and rules pages. A
`summary` store's block is one line, and the service returns its rules in `store_rules` with each caller's first
call that names the store (once per caller, client and store every 12 hours). Large mirrors should be `summary`.

Not every client passes server instructions to its model. GitHub Copilot CLI includes them only for servers on
its allowlist, unless it is started with `--allow-all-mcp-server-instructions`; it has no setting for this. Claude
Code passes them on. So by default (`WS_RULES_DELIVERY=both`) the full stores' rules also come back in
`store_rules` with a caller and client's first call of any tool (`stores`, `search`, `list`, `read`, a write), on
the same 12-hour clock. `first-call` leaves the rules out of the instructions (each store gets one line) and
relies on that; `instructions` sends them only in the instructions, as before 2.1.

### Registry (`stores/<name>.yaml`)

The service reads `repo`, `branch`, `default_search`, `instructions`, `archived`, `instance` and `web_url` (where
people view the repo, for links in results, when it can't be derived from the remote). The provisioning
job reads `kind`, `writer`, `owners`, `readers` and `purpose`. See
[`provision/registry-example/`](../provision/registry-example).

## Repos: one per team and concern

A repo is a unit of ownership and writing, not of access:

| Store | Repo | Writer |
|---|---|---|
| Team workspace | `kw-<team>-workspace` | the service (people and agents) |
| Docs mirror | `kw-<source>-docs` | that source's sync job (a GitHub App) |
| Backlog mirror | `kw-backlog` (one; split only if one sync job can't keep up) | backlog sync job |
| Org-wide practice | `kw-org-<topic>` | the service; owners are the practice's owners |

Add a repo for a new owner or a new writer, never to restrict who reads: that is the gateway's job, or a
separate instance's. Search large mirrors only when named (`default_search: false`), so they don't swamp the
workspaces' rankings, and make them `instructions: summary`.

**Creating a store:** open a pull request that adds `stores/<name>.yaml` to the registry. CI runs `provision.py`
as a plan, and applies it on merge:
1. It creates the repo: a workspace from the store template, a mirror empty.
2. It names the owners team in CODEOWNERS.
3. It applies a ruleset to the default branch. On a workspace, only the service's App pushes directly and
   everyone else goes through reviewed pull requests. On a mirror, only its sync App pushes. Neither allows
   force-push or deletion.
4. It grants the teams access.

Within a minute the service rereads the registry and starts serving the store, with no deploy. The Apps are
installed once on the organisation, so a new repo needs no keys or per-store secrets.

## Monitoring

- **Starting up:** the listener starts at once; the first sync (clone, pull and index every store, in parallel)
  runs behind it. A large store's first index can take minutes. Until a store's first sync ends, tools on it
  answer "store X is still syncing (indexing, 4000 of 16000 files); retry in N s", `search` leaves it out, and
  `stores` lists it as syncing. The log shows progress every 1000 files or 10 s. `cli check` waits for the first
  sync (`--wait`, 900 s by default). A restart with the data volume kept is quick: the clones and index are reused.
- **Endpoints:**
  - `/livez`: the process can start git. Use it for Docker's health check. It answers during the first sync.
  - `/healthz`: 503 `syncing` with each store's progress while the first sync runs. Then: the instance serves
    at least one store, every store had a good sync within `WS_HEALTH_MAX_AGE`,
    no store's last push failed, and the registry and caller files loaded within `WS_HEALTH_MAX_AGE`. A push
    failure or an empty instance shows at once; a registry or caller file that stops loading shows only once
    the last good load is older than `WS_HEALTH_MAX_AGE` (5 minutes by default), and until then the last good
    set stays in force. `/status` shows a load error at once. Use `/healthz` for monitoring.
  - `/status`: JSON per store; `phase` is `syncing` (with a 503, and per store `phase`, `indexed` and `total`)
    until the first sync ends, then `ready`. `push_reason` says why the last push failed, while it is failing: `ownership`
    (git's safe.directory check; see the quick start's note on bind mounts), `permission` (credentials, write
    access or a branch rule), `network`, or `other`. A race with another writer is not a failure: the service
    fetches and redoes the write on top of theirs (up to 6 times, backing off), and `/metrics` counts it. For every other reason the agent is told not to retry.
  - `/metrics`: Prometheus metrics: up, sync age, failing pushes, push races, files, tool calls by result,
    instruction size.
  - Alert on `workspace_up == 0` or `workspace_store_sync_age_seconds > 300`.
- **Audit:** one JSON line per tool call, reads included, on logger `workspace-mcp.audit`. Fields: `user`,
  `client`, `via`, `tool`, `store`, `path`, `ok`, `ms`, `run`, `commit`, `error`; a search adds `phases`, ms
  spent waiting for a search process (`wait`), matching (`match`), weighing coverage (`coverage`), making
  snippets (`snippet`) and links (`links`). Ship stdout to the log platform.

## Capacity and scaling

- **Searches run in parallel** in up to `WS_SEARCH_WORKERS` processes; writes go one at a time per store.
- **Each search process's memory grows with the index**: about 17 MB of PSS with a 100 MB index, about 42 MB
  with a 362 MB one (index pages it has read, and SQLite's caches). Eight processes and the server can come to
  0.5 GB on a large store. Size the container's memory limit, or lower `WS_SEARCH_WORKERS`, from your own store:
  after a burst of searches, read `Pss` in `/proc/<pid>/smaps_rollup` for each process in the container. Fewer
  processes means searches wait for each other sooner; the audit log's `wait` phase shows how long.
- **One instance per data volume** (a lock in `WS_DATA`). To scale, shard stores across instances; never run two
  instances on one volume.
- **One writing instance per store.** Two instances can write to one repo safely (every push is checked against
  the remote, and a lost race is redone), but each serves reads and search from its own clone, which catches up
  only at its sync (`WS_SYNC_SECONDS`): a page written on one is missing on the other for up to that long. A
  missing page's error says when the instance last synced, once it has pulled commits it didn't make.
- **`/data` on a Docker-managed volume, not a host bind mount** on Docker Desktop (Windows, macOS): the host
  file share makes git and SQLite many times slower (one store of about 16,000 pages: first sync 15 minutes and
  calls of 1.4 to 33 s on a Windows bind mount; 14 s and about 0.3 s on a volume). A new volume belongs to the
  image's user (uid 65534); to run with `--user`, `chown` the volume to that user first and mount it with
  `nocopy` (see the README's quick start and "The data volume"). On Linux a bind mount is fine.
- **Writes** run one at a time per store: commit and push, with no fetch first (the push is refused if the remote
  moved; then the service fetches and redoes the write). A write costs one push round trip plus a few local git
  calls: with a remote 0.75 s away, 8 writers at once each waited about 3.6 s at the median. An edit made from an
  out-of-date revision is merged unless it changes the same lines as a newer change, so agents rarely redo
  writes. A race isn't counted as a push failure.
- **Reads don't wait for writes:** `read` serves the last commit the instance pushed or pulled, without the store
  lock. A store with no remote (a personal instance on a local clone) reads its working tree, under the lock.
- **Index:** SQLite FTS5 at `WS_DATA/index/index.sqlite`, refreshed from the git diff after each write and sync.
  At 30,000 files: full rebuild 5.6 s, refresh 10 ms, query 50 ms. To force a rebuild, delete the file and
  restart. Consider another engine past about 500,000 sections, or once a rebuild takes over 10 minutes.
- **Processes:** keep `init: true` (git's helper processes must be reaped) and a `pids_limit`. Automatic git
  maintenance is off, and `git gc` runs every `WS_GC_HOURS`.

## Runbooks

- **Review a proposal.** An agent's `propose=true` change arrives as a pull request from `propose/<run>`
  (with a GitHub App), or as a pushed branch plus a link that opens one. Review and merge it like any pull
  request. The service serves the merged text within a minute. To reject it, close the pull request and delete
  the branch.
- **Undo an agent's work.** The agent runs `revert` with its `commits` or run ID. A person uses
  `python -m workspace.cli runs --store S` to find the run, then
  `python -m workspace.cli revert --store S --run label~abc123`. Set `WS_URL` and `WS_TOKEN`; the CLI lists
  what it will undo and asks before reverting.
- **Garden.** `python -m workspace.cli garden <clone>` lists pages over budget, stale `verified` dates, missing
  titles and broken links. Run it on a schedule with a gardener agent (a direct token) that fixes what it finds.
- **Remove content from history (a leaked secret, personal data):**
  1. Rotate the secret first. Removing it doesn't undo the exposure.
  2. Set the store `archived: true` in the registry, so writes stop within a minute.
  3. In a fresh mirror clone (`git clone --mirror`), rewrite history with
     `git filter-repo --replace-text expr.txt` (or `--invert-paths --path <file>`). Force-push with an admin
     bypass of the ruleset.
  4. On GHES, ask the admins to purge cached refs and run repository GC.
  5. Stop the service, delete the store's clone (`WS_DATA/stores/<name>`) and the index
     (`WS_DATA/index/index.sqlite*`), and start it. Both rebuild from the cleaned remote.
  6. Unarchive the store, and tell everyone with a clone to re-clone. Revisions of rewritten files change, so
     agents re-read them. Commit IDs from before the rewrite are gone, so old run IDs can't be reverted.
- **Rotate the App key.** Generate a new private key in the App's settings, update `WS_GITHUB_APP_KEY_B64`,
  restart, then delete the old key.
