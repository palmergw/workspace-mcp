# Changelog

## Unreleased

- **Build artifacts are no longer tracked.** 2.9.2's commit added `workspace_mcp.egg-info/` and `uv.lock` by
  mistake; the tracked egg-info made `git pull` abort after `pip install -e .`. Both are removed and ignored
  (the supported uv path runs with `--no-project`, so there is no lock). If your checkout lost its egg-info on
  pulling this, run `pip install -e .` again.

## 2.9.2 (2026-12-14)

- **The earliest copy of a duplicate, and a log line, can't be unappended** (a 2.9.0 regression). Shortening
  the instructions dropped "never remove yours because of a line added after it; never remove a log line",
  which then reached only an agent whose append already had a similar line before it. The first filer, seeing
  a later copy on re-reading, removed its own line while the later filer removed theirs: 12 of 23 unappends in
  the evaluation's runs (0 of 13 on 2.8.4), leaving an item with no row for 8–21 s or for good. Now `unappend`
  is refused when every similar line on the page was added after the append (by git ancestry), saying the later
  copies' authors remove theirs, and on a log page; `remove_others=true` is for a person tidying up. An append
  with no similar line can still be removed by its author. The rule is back in the instructions and `edit`'s
  description (about 230 characters).

## 2.9.1 (2026-12-13)

- **An append needs no read.** `edit append=` never needed a revision, but the description told agents to
  give the one they read, since that was the only way to get the duplicate check, so agents read whole pages
  (on a 37 KB page the read cost far more than the append). Without a revision, the result now lists `similar`:
  lines already in that section or page that share an identifier or most words with the new ones, with the
  same keep-earliest `check` and `unappend` offer, so racing filers still keep exactly one copy. Given a
  revision, it works as before (`added_since`, and `similar` among those). Log pages get neither. The tool
  description and instructions now say an append needs no read or revision.

## 2.9.0 (2026-12-13)

- **The tool definitions cost about half as much on every turn.** Clients that load tool schemas up front pay
  for them on every turn whether or not the server is used. Measured in Claude Code as the first turn's input
  tokens ("Reply with the single word ok"), with and without the server: 7,858 → 3,785 with schemas loaded up
  front, 1,293 → 681 where it defers them. How:
  - Tool descriptions say what an agent needs to choose and call the tool (2,359 characters, was 6,156); the
    detailed rules live where they apply: the append result's `check`, and the refusals for conflicts,
    others' fresh lines and protected pages, which already carried them. The server instructions are shorter
    too (1,500 characters, was 3,300).
  - Advertised schemas drop titles and the null branch and `default: null` of optional parameters.
  - `WS_TOOLS=read` offers only `stores`, `search`, `read` and `list`, for deployments or agents that never
    write: 1,924 tokens with schemas up front, 385 deferred.
  - A read-and-write task (find, read, append, edit) with a small model made the same calls with no errors
    before and after; with the shorter text it stopped passing a `run` label, so `edit` says how again, and
    now every write carries the run ID. `edit` and `create` still return only revision, commit and run.
- **No parameter aliases; an argument a tool doesn't take is refused.** `old_string`/`new_string`,
  `old_text`/`new_text`, `ref` and `filter` are gone: they were guesses at what agents might send, with no
  record of one being sent. The SDK dropped any other unknown argument without a word, so `filter` for `filters`
  ran an unfiltered search and `revison` lost the revision. Now the call is refused and audited: "unknown
  argument 'filter'; search takes: query, stores, filters, …", so a wrong name costs one retry and the error
  teaches the right one. Clients that sent an alias get that error once.

## 2.8.5 (2026-12-13)

- **The store template demotes archived pages too**, as the operations doc says (`status: [retired,
  archived]`); 2.8.4 changed only the doc. A test now keeps the template's `search.demote` and `meta_fields`
  in step with the documented store.yaml.

## 2.8.4 (2026-12-13)

- **A call without `store` uses the instance's only store, or says which to give.** `edit unappend=<id>` (and
  a path with no store) returned "no store None; stores: ['team']". Every tool now takes `store` as optional:
  with one store served it is used; with several, the error is "give store= (one of: …)", and a misspelled
  name gets "no store 'x': give store= one of: …". `unappend` without a store finds the store that holds the
  append's commit.
- **A log's archive stays demoted in search.** The size warning on a log page now names the archive
  `<page>-to-YYYY-MM-log.md`, which still matches `*-log.md`, so a store that demotes logs demotes their
  archives too (and treats them as logs). The store.yaml example demotes `status: [retired, archived]`.

## 2.8.3 (2026-12-13)

- **The size warning on a log page no longer says to move its logs to a `-log-log.md` page.** A log over the
  store's page budget is told to move its oldest entries to a dated archive page (`<page>-to-YYYY-MM.md`,
  frontmatter `type: log`, `status: archived`) and link it from the log's intro; other pages keep the
  `<page>-log.md` advice.

## 2.8.2 (2026-12-13)

- **"Changed in place" is judged by identity, not resemblance.** Replacing another author's fresh table row
  with a different row passed the guard, because rows share their pipes and layout (character ratio 0.5–0.75
  between unrelated rows). A line that carries an identifier (ITEM-5, a link target) now counts as changed in
  place only if the replacement keeps one of them; a line with none falls back to shared words or characters,
  table rows compared by cell text.
- **The actor rule is gone.** It kept dated bullets apart when the word after the date differed, which hid real
  duplicates on ordinary pages ("2026-12-12: Texas ack mailbox stalls…" vs "…: TX ack mailbox stalls…").
  It existed for log sections on ordinary pages; since 2.8.1 a log is decided by the page (and the convention
  puts logs in `*-log.md`), so nothing is left for it to protect. A shared identifier is a likely duplicate
  wherever the page isn't a log.

## 2.8.1 (2026-12-13)

- **A log is decided by the page, not by a line starting with a date** (a 2.8.0 regression). An index whose table
  starts with a Date column got "this is a log ... Do nothing" on every row (20 of 20), so a second filer's
  duplicate row was kept; dated bullets on a concept page too. A page is a log if its frontmatter says
  `type: log`, it is a `*-log.md` page, or store.yaml `logs` (globs) names it.
- **`similar` matches shared identifiers again.** 2.8.0 dropped any pair where each line named something the
  other didn't, which hid real duplicates ("(ITEM-2, x509 renewal)" vs "(ITEM-2, see R273)"; "by A1" vs "by
  A2"). Now only two dated bullets whose first word (the actor: "2026-12-12 A3 filed …" vs "… A4 filed …")
  differs are kept apart; table rows never are.
- **The fresh-append guard covers merges and page deletes.** Replacing another author's fresh line with fewer
  lines (merging it into yours), or with something unlike it, counts as removing it; changing it in place still
  doesn't. `delete` of a page holding other authors' lines from the last 10 minutes is refused the same way, and
  takes `remove_others=true`.

## 2.8.0 (2026-12-13)

- **Log lines are never offered as duplicates.** "- 2026-12-12 A3 filed ITEM-2" and "… A4 filed ITEM-2" record
  two events, but `similar` matched them on the shared item id (and on their words, since "A3" and "A4" were
  too short to count), and agents unappended their own log lines twice in six runs, leaving the log short. On a
  log page (frontmatter `type: log`, or a `*-log.md` page) or for lines that start with a date, an append gets no
  `similar` or `remove_mine_if_duplicate`, and `check` says each line is its own entry: never remove yours. Lines
  where each names something the other doesn't (a letters-and-digits token of any length: A3 vs A4) are no longer
  `similar`. The instructions say log entries are never duplicates of each other.
- **An edit that deletes lines another author appended in the last 10 minutes is refused**, with "its author
  removes it (the earliest copy stays); never remove other agents' lines". An agent that never filed a row had
  tried to delete others' duplicate rows with old/new, racing their authors. Changing such a line, deleting your
  own, or deleting older lines is unaffected; a person tidying up on purpose passes `remove_others=true`. Like
  `unappend`, "another author" is the caller's identity.
- **The service no longer targets native Windows; Windows clients stay covered.** CI drops the native Windows
  job (about 4 minutes on every push): the service runs on Linux (the image, a server) or macOS, and on Windows
  in Docker or WSL. The Windows-only server code is gone (the `msvcrt` lock, the `%LOCALAPPDATA%` default,
  Windows quoting in `check --stdio`); started natively on Windows it says to use Docker or WSL. What Windows
  clients send is tested on Linux, and two gaps were fixed: CRLF text in `old`/`new` on an LF page was refused
  as "found 0 times", and a `notes\page.md` path wasn't found. CRLF pages, CRLF appends, new pages with CRLF
  and a BOM, and git `autocrlf` were already covered.

## 2.7.1 (2026-12-13)

- **`unappend` needs no path.** An append touches one page, which its commit names, so `unappend` finds it from
  the id. `edit` without a path crashed with "internal error in edit" (a smaller model retried 5 times); every
  write without a path now refuses with "give the path of the page". `check` spells out the whole call
  (`edit path='<page>' unappend='<id>'`).
- **`unappend` removes only your own appends.** Another author's append is refused: "those lines were appended
  by X, not you; ... Never remove other agents' lines." The author is the caller's identity, so agents sharing
  one token are not told apart; a person can still edit any line out.
- The instructions add: appended lines stay in the order they landed; don't move them. (An agent unappended and
  re-appended its row to put it last, leaving the item without a row for 2 s.)

## 2.7.0 (2026-12-13)

- **`edit` with `unappend=<append_id>` removes exactly what one append added**, wherever those lines now sit
  (`git blame` follows them), with no revision. Removing an appended line with old/new was refused in 16 of 26
  tries with agents racing: 12 for touching lines others had added or removed next to it, the rest for a missing
  or mistyped revision or a line already gone. Already gone: it succeeds with "already removed by X". Changed by
  someone since: refused. Every append result carries its `append_id` (`commit:first-last`). Identical copies
  are handled: git can't tell identical lines apart, so when another agent's unappend is recorded as removing
  your copy, theirs stands in for yours and is removed instead (tested with 4 identical rows, either order).
  An append's leading blank line goes only with its text, and only append commits are accepted.
- **One rule for duplicates: keep the earliest copy.** With 4 agents filing one item, three removed their own
  copies, including the first, and the item had no row for 13 s; agents also removed others' lines. The
  instructions and `check` now say: remove yours only if a line added before it says the same (`added_since`
  lists exactly those); never remove other agents' lines, or yours because of a line added after it. `check` ends
  with "Otherwise do nothing".
- **`similar` and `remove_mine_if_duplicate` replace `remove_mine`.** A smaller model removed its own unique row
  because `remove_mine` read as an instruction. `similar` lists the lines in `added_since` that share an
  identifier-like token with yours (letters and digits, such as ABC0012345), a link target, the same words or
  most of its words; `remove_mine_if_duplicate` (the `append_id`) is offered only when `similar` isn't empty.
- **Clearer refusals.** A revision that isn't a version of the page says so (malformed, or not among its last
  500 versions) instead of "changed since you read it"; old text that isn't in the version named says that. An
  edit others already made (a line someone already removed) succeeds with "already removed (by X); nothing to
  do" instead of failing with "no change".

## 2.6.0 (2026-12-12)

- **`append` takes the revision the agent read, and lists what others added since.** With no revision to check,
  two agents that each read a list, found their entry missing and appended both landed; the stale-revision refusal
  used to catch this by accident. Given `revision`, `append` still never refuses, but the result's `added_since`
  lists the non-blank lines others added to that section (or the page) in between, up to 20 (`added_since_more`
  counts the rest; the latest are kept, as they sit nearest the new line), with a `check` telling the agent to
  remove its line if one already says the same, and `remove_mine`, a ready edit that removes it (scoped by line,
  so an exact repeat doesn't match twice). An agent's
  own back-to-back appends list nothing; a revision that isn't a recent version says so (`added_since_unknown`).
  The server can't spot duplicates itself: they are usually worded differently.
- **A blank line between list items or table rows is dropped on append.** The hint "start with a blank line for a
  new paragraph" led agents to append "\n- item" to a list, spacing it out, or "\n| row |" to a table, ending the
  table. The hint now says it is for prose only, and when the section ends in a list item or table row and the text
  starts with one, the blank line is dropped.
- **An edit that only adds lines next to others' additions is told so, not "overlaps".** Two edits that each
  insert a row after the same line still can't be merged (git can't tell which goes first), but the refusal
  called it an overlap with "the text you are changing". When every conflicting part is lines both sides added
  at one place (decided from the merge's own conflicts, so the same `verified` bump on both sides or edits
  elsewhere on the page don't change it), it now says so, lists the lines the others added there (up to 10), so
  the agent can see whether its row is already there without re-reading, and points to `append=`. A real
  overlap keeps the old message.
- **A read of a path without its folder is served** when exactly one page has that path inside a folder
  (`incidents.md` → `team/incidents.md`): the result's `path` is the full one, `resolved_from` the one given, and
  a note says to use the full path to edit. Writes, and reads with more than one match or only the same name in
  another folder, are still refused with "Did you mean". Missing paths were the most common refusal.
- **The missing-page error mentions the last sync only once others write.** "Last synced N s ago" is shown only
  after this instance has pulled commits it didn't make; for the only writer it was noise.
- **Run labels with spaces are normalised, not refused.** Characters a label can't hold become `-`, repeats
  collapse, and the label is cut to 56 characters: "A6 ticket 42" is stored as `A6-ticket-42`. The same input
  always gives the same label, a run ID's `~abc123` suffix is kept, and `history(run=)` and `revert` normalise it
  too. Refused only when no letter or
  digit is left.

## 2.5.0 (2026-12-12)

- **Edits to other parts of a page merge instead of being refused.** A page's revision is the hash of the whole
  page, so any change refused every edit to its other sections: 8 agents editing their own sections of one page
  needed up to 5 tries each. An edit sent with an out-of-date revision is now applied to the page as the agent read
  it (so `lines=` and `heading=` mean what it saw) and merged with the current page (three-way, `git merge-file`).
  It is refused only when a newer change touched the same lines, or lines next to them; lines both sides added
  at the same spot count, since git can't tell two log entries from two contradictory updates. The result says
  `merged`. A delete still needs the current revision.
- **`edit` with `append=`** adds lines at the end of a page, or of a section (`heading=`, after its
  sub-sections), with no revision: it is never refused for a conflict (protection and the secret scan
  still apply). Start the text with a blank line for a new paragraph.
  `revision` is now optional in the schema, and required for everything but `append`. The instructions tell
  agents to add to logs, lists and tables this way.
- **Reads don't wait for writes.** `read` took the store lock, which a write holds through its fetch and push.
  It now serves the last commit the instance pushed or pulled. With a remote 0.75 s away and 8 writers, the worst
  read went from 12.5 s to 9 ms.
- **Writes push first.** A write fetched, committed and pushed under the lock. It now commits and pushes, and
  fetches only when the push is refused; then it redoes the write on top of the remote's new commits (up to 6
  times, with random backoff), instead of telling the agent to redo it. With a remote 0.75 s away: 8 writers at
  once, median 3.6 s each (was 7.1 s); two instances with 4 clients each creating pages, 24 of 24 created (2.4.0:
  12 refused with "push refused"). An agent can still see "push refused" if the other writer wins 6 times running.
- **A missing page says what was meant:** "Did you mean 'team/incidents.md'?" for a path given relative to its
  folder, or a page of the same name elsewhere. On a store with a remote, the error says when the instance last
  synced, since a page written through another instance appears only after the next sync. The operations guide
  now says to run one writing instance per store.
- **`bench/writes.py`** measures write contention against a slow remote, as above.
- **Docs: a search process's memory grows with the index** (about 17 MB with a 100 MB index, 42 MB with a
  362 MB one), so size the container or `WS_SEARCH_WORKERS` from your own store; the operations guide says how
  to measure it.
- **Benchmarks: the generated stores are a relative check.** Real stores and queries cost 2.5 to 5 times more per
  search; `bench/latency.py` takes `QUERIES=file` with plain query strings, to time a real store.

## 2.4.0 (2026-12-12)

- **Searches run at once.** Every search ran under the index's one lock on one SQLite connection, so searches
  from several agents queued: with 8 at once, each took about 10 times as long. Searches now run in their own
  processes (`WS_SEARCH_WORKERS`, default: the CPU count, at most 8), started as searches overlap, each with its
  own read connections on the index (WAL: a search sees the last commit and never waits for the writer). Threads
  weren't enough: SQLite's memory accounting takes a process-wide lock on every allocation, and so does the
  image's C library (musl), so threaded searches spent most of their time waiting. On a 16,000-page test store
  served from the image, the audit log's median per search is 89 ms with 8 clients at once and 74 ms with one
  (2.3.0: 1,343 and 133 ms). Each process holds about 17 MB. The image now starts the service as
  `python -m workspace`, so search processes don't load the MCP server; `python -m workspace.server` still works.
- **Search costs less.** 2.3.0's coverage pass revisited every matching section for every query word and
  sorted the lot. Each page's words are now indexed once more, per page (stemmed and as written, words only:
  about the size of 2.3.0's unstemmed table, which goes), so coverage is one lookup per word, kept as one row
  per page; only the hits' own sections are read again, and readers map the index file into memory. On the
  same store, one search in the index takes 57 ms at the median and 99 ms at p90 (2.3.0: 81 and 178; 2.2.1:
  91 and 130). Ranking is unchanged: on 172 test queries every hit, heading, `matched` and `missing` is the same
  as 2.3.0's. The index schema moves to 8: the first start rebuilds it, and the index is about 2% larger.
- **The audit log times each search.** A search's line has `phases`: ms waiting for a search process (`wait`),
  matching (`match`), coverage, snippets and links, so a slow search can be diagnosed.
- **Benchmarks in the repo.** `bench/` has the tools behind these numbers: generated test stores, per-search
  timing alone and under load, and a top-10 diff between versions to check that ranking hasn't moved.

## 2.3.0 (2026-12-12)

- **Search ranks the page with every word first.** Search used to rank sections by bm25 over any of the
  words, so pages repeating two common query words (in title and headings) buried the one page that had them
  all; on a 16,000-page test store that page ranked past 50. A page's score is now its best section's bm25 times
  (its share of the query) cubed, where coverage counts the whole page (title, frontmatter and every section)
  and each word weighs its idf: a page missing a rare word drops far, one missing 'the' or 'how' barely moves.
  Strict all-words-first was tried and ranked worse on real agent queries, which often add a word the answer
  lacks. `a OR b` (capital OR) is one slot either word fills; a "quoted phrase" is one term.
- **A word as written beats one that only shares its stem.** Porter stems 'general' and 'generated' alike, so
  a page about one flooded searches for the other. The index keeps the words as written too (a contentless
  table, about 5% of its size), and a word a page has only through its stem counts half. Inflections
  (contact/contacts, fail/failed) still count in full. The index schema moves to 7: the first start rebuilds it.
- **Hits say which words matched.** Each hit lists the query words its page has (`matched`) and the telling
  ones it lacks (`missing`), and shows the section that holds the most of the query.
- **Question words don't count.** Function words (how, do, the, for, …) are left out of ranking and of
  `matched`/`missing`, unless quoted or the query has nothing else; in a large store (over 2,000 sections) so is
  any word in more than 30% of sections. This also keeps long questions as fast as before.

## 2.2.1 (2026-12-11)

- **CRLF pages keep their frontmatter.** A page saved with Windows line endings (or a UTF-8 BOM) lost its
  title, filters, tags and aliases: the frontmatter pattern took only LF. It now takes either, in the store, the
  importer and the garden. Pages stay byte for byte: `read` shows a CRLF page's lines without the CR and says so
  (`line_endings`), and `edit` text quoted with plain newlines matches and keeps the page's CRLF. The index
  schema goes to 6, so the first start rebuilds it and picks up pages indexed without their frontmatter.
  `garden` reports mixed line endings, and reads files as stored. Config files are read as UTF-8 on Windows too.
- **A read-only store says why.** `check --write`, `create`/`edit`/`delete` and `stores` (`read_only`) give the
  reason and the fix: no `store.yaml` (copy `provision/store-template/` or add `kind: workspace`), `kind: mirror`,
  another kind, or archived.
- **Proposals keep a page's bytes.** A proposed edit read the page through a text-mode pipe, which turned a CRLF
  page into LF (on every OS); on Windows it also stored CRLF while returning the LF revision, so the next
  proposal in the run was refused as stale. Page content now goes to and from git as bytes.
- **The whole suite runs on Windows.** Plain `pytest -q` works from the repo root. Tests that need POSIX features
  skip on Windows with the reason; fixture pages are written with LF and git ignores the system config in tests,
  so the suite means the same on every OS; git can't prompt; a test that hangs fails after 300 s
  (pytest-timeout). CI runs the full suite on Windows instead of a subset.

## 2.2.0 (2026-12-11)

A third round of feedback, from a large store (about 16,000 pages) on Docker Desktop.


- **The first sync no longer blocks the server.** The listener starts at once and the first sync runs behind
  it, every store in parallel. Until a store is synced, `/livez` answers 200, `/healthz` and `/status` answer 503
  `syncing` with progress (files indexed so far), tools on that store say "still syncing, retry in N s", and the
  log reports progress every 1000 files or 10 s. A first index is committed in chunks, so searches of the other
  stores aren't held up. `cli check` waits for the first sync (`--wait`).
- **Docs: keep `/data` on a Docker volume.** The quick start puts `/data` on a named volume (with the `chown`
  step and `nocopy` mount that `--user` needs), and the README and operations guide say why: on a Docker Desktop bind mount a 16,000-page
  store took 15 minutes to sync and seconds per call. The "not writable" error gives the `chown` command.
- **Search by filters alone.** `search` with filters (or `path`, change dates, `links_to`) and no words returns
  the matching pages, newest first, so an agent can look a page up by an ID field (`{"number": "S-1042"}`)
  without guessing words. A query with no searchable words (one letter) counts as none. `filter` is accepted
  as another name for `filters`.
- **Push failure detail** prefers the server's own reason (`remote: error: ...`, e.g. a branch rule) over the
  refused ref, and a long line is cut at a word, marked `…`.
- **Empty instance:** `/healthz` and the startup warning say "no stores configured for instance X" and list the
  instances the registry does define.
- **Personal instance author:** a store's local repo config (`user.name`, `user.email`) is read before the
  global one.
- **One version, in `pyproject.toml`.** `/status`, the server's log, `cli --version` and `workspace.server
  --version` read it; the Dockerfile no longer repeats it.
- **Docs: when caller changes take effect.** A table in the operations guide: adding or revoking a caller takes
  up to one sync interval; a broken caller or registry file keeps the last good set, shows in `/status` at once
  and fails `/healthz` only after `WS_HEALTH_MAX_AGE` (5 minutes by default).

## 2.1.1 (2026-12-11)

- **Windows line endings:** the service's clones no longer convert line endings (`core.autocrlf=false`,
  existing clones rewritten), and it writes pages byte for byte. On Windows a page it wrote was saved with CRLF,
  so its revision stopped matching and the next edit was refused as stale.

## 2.1.0 (2026-12-11)

From evaluating it as a replacement for a hosted agent wiki: every client gets the rules and readable results, people get
links, review requests and personal instances, and an existing wiki can be moved in.

- **`check --stdio` on Windows:** a quoted interpreter path (`"C:/Program Files/..."`) works, and the command can
  follow `--` as separate arguments: `check --write --stdio -- python -m workspace.server ...`. CI runs the stdio
  tests on Windows.
- **Push failure detail** in `/healthz` is git's own one-line reason (its first `fatal:` line, or the refused ref),
  not the cut-off end of its output.
- **An empty instance is unhealthy.** `/healthz` fails when the instance serves no stores, and the log says why
  (e.g. the registry has 2 entries, 0 for instance `team-a`). The docs say `WS_INSTANCE` is both the name and the
  registry filter, and that a bad registry or caller file reaches `/healthz` only after `WS_HEALTH_MAX_AGE`.
- **Personal instances author as the person:** without `WS_USER`, commits carry git's `user.name` and `user.email`
  (was `<login>@workspace.invalid`). `WS_USER_EMAIL` goes with `WS_USER`.
- **Bulk create, fast imports.** `create` takes `files=[{path, content}, ...]` (up to 500) and commits them once;
  pages it can't create come back in `refused` with the reason. `cli import` uses it, 200 pages per commit
  (`--batch`): 500 pages take 3 commits and about a second, where it was one commit and push per page.
- **Rules reach every client.** The full stores' rules also come back in `store_rules` with a caller and
  client's first call of any tool, since some clients (Copilot CLI) drop server instructions. A summary store's rules
  come with the first call of any tool that names it. `WS_RULES_DELIVERY=instructions|first-call|both` (default
  both).
- **Reads fit every client.** `WS_MAX_CHARS` now counts the bytes of the whole result as the client receives it
  (JSON escapes, non-ASCII and any rules included) and defaults to 18000, below Copilot CLI's 20,480-byte inline
  limit (was 40000 characters of text). `WS_MAX_CHARS_CLIENT` sets a cap per client.
- **Secret scan:** connection-string passwords (ADO.NET, ODBC, libpq keyword DSNs) of 6+ characters are refused
  when the line also names a server or host; placeholders such as `<from vault>` and `${DB_PWD}` are not. A store
  can add its own patterns: `secret_scan: {patterns: [...]}`.
- **Push failures say what to do.** Only a race with another writer tells the agent to re-read and redo. An
  ownership (safe.directory), permission or network failure tells it the operator must fix the service, and
  `/status` and `/healthz` show the reason.
- **Quick start works on Docker Desktop.** The image ships a system git config that trusts repos under `/kb` and
  `/data` (bind mounts look owned by root there, so git refused the local remote). The README creates the bare repo
  with `--initial-branch=main`. `tests/quickstart.sh [desktop]` runs the quick start as written.
- **Links for people.** `read`, search hits, `create` and `edit` return `url` (a permalink at that revision, at the
  section's heading or with the lines marked) and `url_latest` (on the branch); `history`, `revert` and `delete`
  link the commit. The web address comes from an https or ssh remote, or the registry's `web_url`; a local
  remote has none.
- **Pasted links:** `read` and `edit` take `url=` (or `ref=`) instead of store and path: a web link to a page in a
  served store, with `#L40-L80` or `#heading`, or `store:path#Heading`. A link to an older revision comes with a
  note to check the text.
- **Review requests.** `create` and `edit` take `review="<what to check>"`, recorded as a `Review-Requested:`
  trailer; the result links to the run's changes. The `reviews` tool and `cli reviews --store S` list open requests
  (who, notes, compare link, pages) and unmerged `propose/*` branches; `--done KEY` closes one with an empty
  `Reviewed:` commit that records who.
- **Personal instances.** `python -m workspace.server --stdio --store me=<url>` serves one person over stdio: no
  port, token or App; git uses their own credentials and writes are attributed to `WS_USER` or the login name.
  `cli check --stdio "<command>"` checks one. The instance lock falls back to `msvcrt` where there is no `fcntl`,
  and store paths are `/`-separated on every OS, so the server can run on native Windows (not yet tested there).
- **Several servers per client.** The instructions, `stores` and `/status` name the instance (`WS_INSTANCE`) and
  say that other knowledge servers may be connected; tool descriptions no longer imply there is only one.
- **Caller files.** Direct callers can come from `callers/<name>.yaml` (`token_sha256`) in the registry, or a
  folder named by `WS_CALLERS`, reread every sync: add a file to let someone in, delete it to revoke. A bad file
  keeps the last good set and shows in `/status` and `/healthz`. The registry also takes `web_url`.
- **Wikilinks.** `garden` resolves `[[Title]]`, `[[Title#Heading]]` and `[[Title|shown]]` by frontmatter title,
  then alias, then file name, and reports the ones that match no page or heading. `search` takes `links_to=<path>`
  (backlinks, from relative links and wikilinks); with no query it lists every page that links there. The index
  rebuilds once (schema 5).
- **Importer.** `cli import <zip|dir> --store S [--into F] [--map a=b] [--drop x,y] [--dry-run]` brings in a markdown
  wiki export as one run: dates as `YYYY-MM-DD`, folder pages to `<folder>/index.md`, unrendered block syntax
  listed and kept, likely secrets reported and held back, zip paths checked to stay inside the import.

## 2.0.0 (2026-12-10)

Ready for an organisation behind an MCP gateway.

- **Access moves upstream.** An MCP gateway decides who reaches the service and which tools they may call; every
  accepted caller sees every store. Identity, from a gateway-signed JWT, a gateway token plus a user header, or a
  direct token, is used for attribution. Only gateway callers may set `X-Agent-Run`. `store.yaml` `access` lists
  are ignored; their `access.paths` folders stay protected.
- **Protected pages** (`store.yaml`, `handbook/`, the guidance pages) change only by pull request. Agents propose
  with `propose=true` on `edit`, `create` or `delete`: the change goes to a `propose/<run>` branch and, with a
  GitHub App, a pull request.
- **Refused for everyone:** symlinked paths (never followed or indexed), and writes that look like secrets.
- **Edits:** `edits=[...]` applies several changes atomically in one commit. `old_string`/`old_text` aliases are
  accepted. A stale revision is accepted when every later commit is the caller's own run. The stale error no
  longer echoes the current revision. `heading` with `lines`, and `lines='-15'`, both work. Writes over the page
  budget return a warning.
- **Search:** the index persists on the volume and refreshes from the git diff (30,000 files: 5.6 s rebuild,
  10 ms refresh). One hit per page, with `also`. Adds path, list, range and date filters, and frontmatter meta
  fields. Each store can set exclude, demote and default.
- **Instructions:** each store is full or summary, under a total cap. A summary store's rules come with each
  caller's first read or write there.
- **Stores:** from a registry (git or path) reread every sync, with per-instance selection and GitHub App
  installation tokens. `provision/` creates repos, rulesets, CODEOWNERS and team access.
- **Operations:**
  - `/livez`, `/healthz` (sync age, failing pushes, registry), `/status`, `/metrics`;
  - a JSON audit line per tool call;
  - a single-instance lock;
  - scheduled `git gc` with automatic maintenance off.
- **CLI:** `runs`, `history`, `revert` over MCP; `garden`; `check` after a deploy.

## 1.x (2026-11)

A single-team pilot: token access lists in `store.yaml`, MCP spec 2026-07-28 with older clients still
supported, run IDs issued by the service, and guidance served from protected pages.
