# einherjar

The local client of the Einherjar fleet layer. One executable, `einherjar`, that signs this machine
in, starts an agent session, records the consult in the fleet registry, and closes it.

It is a distribution of its own: `httpx`, a keychain, and on Windows what a tray icon needs. The server that serves the
procedures and owns the registry is `einherjar-server`, installed separately. This package never
imports it and never runs it.

Python 3.12+ and [uv](https://docs.astral.sh/uv/).

## Install

The client is published by the Einherjar server, not by a package index: the running server hands out
the one wheel bundled with it. Read the instructions from that server — the MCP resource
`resource://client/install`, or `GET /v1/resources/cli` on the same server — and run the command it
reports:

```sh
uv tool install --force <the wheel URL that endpoint reports>
einherjar login
```

That endpoint is authoritative: the version, size and SHA-256 it states describe the bytes it will
serve, and its version need not match the server's. `--force` replaces an older combined install of
the same distribution, and upgrades are explicit — nothing checks for, or installs, a new version on
its own.

For development against this checkout, `uv tool install ./packages/cli` installs the same package
from source.

`einherjar login` opens one browser sign-in and keeps the refresh token in the OS keychain (a
`0600` file with a warning on a machine that has no keychain). The authorization request asks for
consent explicitly, because the issuer otherwise withholds `offline_access` and the client would get
no refresh token; with one, it renews the access token by itself, so signing in again is only needed
once that stored credential expires or is revoked.

## Commands

```sh
einherjar login                                  # sign this machine in, once
einherjar ask <agent-or-ref> --prompt "..."      # consult a teammate and wait
einherjar spawn --prompt "..."                   # start a fresh session, no fleet awakening
einherjar spawn --worker FILE --prompt "..."     # start a lean Claude Code worker
einherjar shared-worker --claude --prompt "..."  # quick task for the one shared worker
einherjar workers [--json]                       # this machine's workers and their questions
einherjar allow <ref> <question>                 # yes to the question with this id, and wait on
einherjar deny <ref> <question> "<reason>"       # no to it, and wait on
einherjar stop <ref> | --all                     # interrupt; the worker stays open
einherjar wait <ref>                             # wait for what an open worker says next
einherjar read <ref>                             # open a worker's conversation as a page
einherjar close-worker <ref> [--no-save]         # an agent commits, pushes and saves, then closes
einherjar result <session-ref>                   # read historical envelope or reply log
einherjar sessions [--project P] [--status S]    # list recorded consults
einherjar wrap-up <session-ref>                  # let an awakened agent save its memory
einherjar install --harness opencode             # register the served MCP server in a harness
einherjar install --harness claude
einherjar install --harness joro-voice           # show the workers in Joro's voice
einherjar uninstall --harness joro-voice         # undo that, before the client is removed
```

`ask` takes an agent name — which awakens as that agent — or a session reference,
which resumes that conversation without an awakening. `spawn` takes no target and no awakening.
OpenCode references start with `ses_`; Claude Code references are UUIDs. Both forms accept
`--model` and `--theme`, and on Claude Code `--effort` and `--worker`.

Wherever a command takes a session reference, its beginning is enough: `einherjar wait aa75`. It
needs at least four characters, after `ses_` for OpenCode, and has to fit only one of the sessions
recorded on this machine, open or closed. When it fits several, the command does nothing and lists
them with agent and task. A session that is not recorded here needs its whole reference. Letters
from a to f alone, such as `facade`, could also be an agent's name: when they fit a session, `ask`
does nothing and wants more of the reference.

A session reference can be continued later with `einherjar ask <ref> --prompt "..."`, on the
machine and platform that own that session history.

Both commands are blocking. For parallel work, the invoking agent runs one through its platform's
completion-aware background shell task and receives its result there. Without that facility, stay
blocking. CLI `delegate`, `spawn --background` and private `_turn` are removed; update scripts to
use blocking calls, never independent shell detachment. The `/delegate-agent` procedure supplies
the platform-specific instructions; `/dispatch-plan` adds supervised approved-plan execution.
An omitted procedure identity selects spawn. A supplied OpenCode alias must have a qualified
`EINHERJAR_MODEL_<ALIAS>` mapping or is refused, not silently replaced by a default.

Alias lookup uppercases the alias and replaces hyphens with underscores; other characters,
including dots, stay unchanged. Prefer a short alias such as `flash`, or pass the qualified
model directly. To set a dotted alias in PowerShell, brace the environment-variable name:

```powershell
${env:EINHERJAR_MODEL_DEEPSEEK_V4.1_FLASH} = 'opencode-go/deepseek-v4.1-flash'
einherjar spawn --model deepseek-v4.1-flash --prompt "..."
```

### Claude Code workers stay open

A Claude Code worker keeps its own Claude after an answer, so the next message needs no new start.
A small background program, its keeper, holds it, also after the command has returned. One keeper
serves one worker: when it dies, its Claude ends with it, the others go on, and the next message
opens the worker again where it stopped. (On Linux and macOS a Claude that is busy at that moment
finishes its turn first.)

- **Names.** `workers` shows the platform of each worker, and its agent and task, such as
  `software-architect: login fix`. A worker without an agent is shown by its task alone. So is an
  agent that client 0.8.0 or older opened, because that one did not write the name down. With
  `--json` they are `agent`, which can be `null`, `platform` and `task`.
- **Silent.** `workers` adds a line to a working worker of which nothing was seen for five minutes,
  such as `working, silent for 54 min, unfinished: Read first.png`. Seen means its words and the
  start or end of a tool call. It only informs: a long build looks the same as a worker that hangs.
  The tray menu shows the time too.
  With `--json`, `silent_minutes` is there for every working worker, and
  `unfinished` for every open one.
- **Reading.** `read` opens the conversation at its newest message, at the bottom. The page does not
  follow the worker: run `read` again for what is new. An open page that is refreshed after that
  keeps its place when you were reading further up. Bold text, tables and code are drawn. HTML in a
  message stays text, pictures are not loaded, and credentials that are recognized in what a tool
  was given are hidden.
- **Folder.** The worker may read and write where it was started, or in `--folder`. On an existing
  session `--folder` moves it.
- **Temporary files.** Each worker has a folder of its own for them, on Windows
  `%LOCALAPPDATA%\einherjar\temp\<beginning of its ref>`, elsewhere `temp/` in the config directory.
  `TEMP`, `TMP` and `TMPDIR` point there, and it reads and writes there without a question. A path
  or a link that leads out of it asks, and so does the folder of another worker. A shell command can
  read elsewhere, as before. The folder is removed when Claude Code has deleted the conversation, and
  not before 30 days without use. `workers` names it from 100 MB on; with `--json`, `temp_bytes`
  has the size, or `null` when it took more than a second to count. The shared worker keeps one folder for all tasks until it is opened anew. A worker
  with a definition has none.
- **Questions.** It asks before it touches another folder, and before what only you may allow: push,
  publish, deploy, deleting outside its folder, throwing away work that is not committed or files
  that it did not make, changing a database, stopping other workers or programs, other people's data, `~/.claude` and installed programs, sending files out of the PC, and
  what costs money. `ask` then returns the question with its id, and `allow` or `deny` goes on.
  Several can be open at once: they are shown one after the other, and an answer returns the next
  one. An answer reaches only the question whose id it names, and only while that one is shown;
  otherwise it is refused and nothing happens. `stop` ends all open questions.
  A question holds everything that a yes allows: the whole command, and for a change of a file what
  goes (`-`) and what comes (`+`). `folder:` and `and later:` name what a yes allows beyond that,
  until the worker is closed. Of a long one the first 3,000 characters are shown, and how many are
  missing; `einherjar wait <ref> --whole` shows all of it.
- **Who finds what to ask.** Four things do. `reason:` in the question says
  which:
    1. A short list of commands always asks: those that push, publish, deploy or reach a database,
       and those of Git that throw away uncommitted work, such as `git reset --hard`, `git clean -f`,
       `git restore .` and `git stash drop`. A single file named after `git checkout` or
       `git restore` is left to number 3. `git stash push` and `pop` are free, but `git -C <folder>
       stash push` asks, because no rule can tell it from a push.
    2. A look at script files. When a command runs one, such as `python tidy.py`, a small model
       (Haiku) reads the command, the file, the script files and modules beside it that it names, and
       the task. This takes about three seconds and $0.0003 to $0.0005 each time; the same command
       with the same files is looked at once. Any doubt asks, and so does a look that fails, takes
       more than 40 seconds, or meets a script of more than 200,000 characters.
    3. Claude Code's own judgement (its `auto` mode), which is told the list above in words. What it
       refuses becomes a question. A yes lets the worker try exactly this command again, once. A no
       reaches the worker with your reason. A yes ends with the turn, and it is for the script files
       as they were when you were asked: when one has changed, it is looked at anew.
    4. The worker's own tool for writing a file asks before it replaces one that Git does not have
       as it is now, unless this worker made it. An edit of a part does not ask.

  Your own settings of Claude Code stay as they are. When your message to the worker names an exact
  command, Claude Code takes that for your permission, unless the short list has it. What the worker
  reads in a file or on a web page did not count as permission when we tried it.
- **What leaves this PC.** The look at scripts sends their text, the command and the task's title to
  Anthropic, with the same sign-in as the worker and as its conversation does. Set
  `EINHERJAR_SCRIPT_CHECK` to `off` to do without it, for workers opened from then on.
- **A net, no wall.** All this catches mistakes and most hidden ways, not every way. A script can
  change after it was looked at, `make` and `npm run` are judged by their name alone, and a model can
  be wrong. What must be safe for certain has to be out of a worker's reach.
- **Your own list.** `.einherjar.json` in the folder replaces the short list:
  `{"askFirst": ["git push *", "make deploy"]}`. It is read when the worker is opened. Leave out
  everyday commands such as `rm *`: with a rule for one, Claude Code asks for every command that it
  cannot take apart, such as a loop with a variable.
- **Busy.** A second message is refused while it works, unless `--interrupt` gives it the new
  instruction instead.
- **Closing it yourself.** `close-worker`, and Close in the tray, let a worker started with `ask`
  finish first: with Hermod's `project-wrap-up` in the mode `agent` it commits and pushes the files
  it changed itself and saves its memory. Closing approves exactly that push: the current branch of
  the repository its folder is in, or of a submodule inside, unforced. Any other push, a deploy or a
  deletion still asks. It stays open and says why when its memory is not saved, when it reports
  something as incomplete, or when a commit made since it was first opened is on no remote. Outside
  a Git repository, and with a worker definition, it saves memory only. The others just close.
- **Closing by itself.** After 55 minutes without work, a worker started with `ask` saves its memory
  with Munnin's `wrap-up`, and closes; the others close after an hour. Nothing is committed or
  pushed. A worker with an open question stays.
- **What is left.** When an `ask` worker closes, however it ends, the client looks for uncommitted
  files and unpushed commits in its folder. `close-worker` and `workers` name them, whoever made
  them. Repositories that are neither around the folder nor submodules are not looked at.
- **Tray (Windows).** One icon for all workers: grey while they wait, blue while one works, yellow
  with cache warming, pink when one needs an answer. The shared worker has one in purple. The menu
  reads, closes and force quits; Force quit saves and pushes nothing. An empty file named `no-tray` in the config directory hides them.

The worker finds its kind, `ask`, `spawn` or `shared`, in the variable `EINHERJAR_WORKER`, so that
hooks and mods can tell whether it may save memories.

OpenCode workers run once for each message, as before, and none of this applies to them.

### Joro's voice

`einherjar install --harness joro-voice` writes `einherjar.json` into
`%LOCALAPPDATA%\Joro\voice\connectors`, and nothing at all where Joro's voice is not installed. From
then on voice starts `einherjar connector` each time it is switched on. It shows the open workers in
voice's bar, and a worker's question once an agent has brought it to the user with `ask-user`; "stop
everything" interrupts all workers, and says which one did not react within four seconds. It runs as
long as voice is on and speaks the lines of `tests/agent-connector.yaml`, so it is not for typing.

The user can also talk to a worker there. A turn belongs to whoever began it:

- While the user is with a worker, its questions are the user's. `ask`, `allow`, `deny`, `ask-user`,
  `wrap-up` and `close-worker` for it are refused with the reason. `stop` always works.
- A command that waits for the worker's reply still gets it. When the user interrupts that work, the
  command ends and says so.
- The worker is told who speaks: at the user's first words, and when the agent speaks again.
- The user is there as long as the connection holds. When voice ends or crashes, the worker belongs
  to the agent again, and an open question goes to whoever began the turn. Nobody closes a worker
  while the user is with it, not even the hour.
- When the user leaves and wants it, the worker writes a short note for the agent, in a turn of its
  own that uses no tools. A command that comes meanwhile waits for it, two minutes at most.
- When the user asks for it in their own words, such as "bring me back to Admiral", the worker brings
  them back with a tool of its own, after its reply. With "nothing to report" no note is written.
  It works only in a turn that the user began, not in a worker from a definition, and only with a
  voice that knows it.
- Voice can show the conversation on its own page while it goes on. It is read from the file in
  which Claude Code keeps the session, so a reply appears there when a whole block of it is written.
- Voice shows how old the worker's prompt cache is, from the time of its last request.
- A question that is too long for one message, over 150,000 characters, can only be denied there.
- A worker that client 0.8.0 or older opened cannot be joined. Close it and open it again.

While it runs the client is in use: switch voice off before you install another version. Before you
remove the client, run `einherjar uninstall --harness joro-voice`.

### Worker definitions

`--worker <file>` starts a Claude Code turn with only what one job needs, instead of a full session
with every tool, connector, setting and project instruction of the machine:

```json
{
  "tools": ["Bash", "Read"],
  "allowedTools": ["Bash(git log *)", "Read(//c/work/reports/**)"],
  "disallowedTools": ["Bash(ls *)"],
  "mcpServers": {},
  "systemPrompt": "You summarise the history of one repository. ...",
  "model": "claude-sonnet-5-6",
  "effort": "low"
}
```

```sh
einherjar spawn --worker history.json --prompt "Summarise this week"
einherjar ask <session-ref> --worker history.json --prompt "And last week?"
```

The field names and their values are those of Claude Code's Agent SDK:

| Field | Type | Meaning | When left out |
|---|---|---|---|
| `tools` | list of names | The built-in tools the worker has; `[]` for none | Required |
| `allowedTools` | list of permission rules | What it may do, such as `Bash(git log *)`, `Read(//c/work/**)` or `mcp__<server>__<tool>` | Nothing is allowed beyond the two exceptions below |
| `disallowedTools` | list of permission rules | What it may never do; wins over `allowedTools` | Nothing extra is denied |
| `mcpServers` | object | Connectors by name, each configured as in `.mcp.json`. Their tools also need a rule in `allowedTools` | No connectors |
| `systemPrompt` | string | The worker's instructions, replacing Claude Code's own | Claude Code's own |
| `model` | string | As `--model`, which wins over it | Claude Code's default |
| `effort` | string | As `--effort`, which wins over it | Claude Code's default |

An unknown field, a wrong type, a blank value or an unreadable file is refused before a session or
a registry row exists. So is an OpenCode target, or an agent name instead of a session reference.

Such a worker stays open too, but it never asks: its definition is its limit.

The user, project and local settings files are not read, nor is any `CLAUDE.md`; settings managed by
an administrator still apply. Anything no rule allows is refused rather than asked. Claude Code
makes two exceptions of its own, inside the working directory: `Read` works, and so do shell
commands it knows to be read-only, such as `ls`, `cat` and `whoami`. Name those in
`disallowedTools` to refuse them too.

Claude Code applies all this to one process only. While the worker is open its limits stay; to open
it again, pass the definition again. The client records which sessions are workers and refuses to
open one without `--worker`, naming the file it last ran from. An edited definition takes effect
when the worker is opened the next time,
except for `systemPrompt`: a session keeps the instructions it started with, so start a new one to
change them.

The prompt and the instructions can be of any length and hold any character: the client passes them
through standard input and a temporary file, and starts Claude Code without a command shim.

### Saving an agent's memory

`wrap-up` saves memory only and leaves the worker open. It requires an existing session reference, not an agent name. It replays pending
tracking before running. If recording the end of any turn fails, that terminal update
is buffered for replay on a later registry call; the turn's own result is still returned.

## Local state

Everything below `EINHERJAR_CONFIG_DIR` (default: the platform's per-user config directory, in an
`einherjar` folder):

- `machine-id` — a minted UUID naming this machine. Stable across runs; never derived from the
  hostname, because the hostname changes and can collide.
- `pending.jsonl` — rows that could not reach the registry, replayed on the next call.
- `credentials.json` — only when the OS keychain is unavailable.
- `workers/<session-ref>` — the path of the worker definition a session last ran from. Deleting it
  lets the session resume as a full one.
- `turns/<session-ref>.out` — accumulated replies from blocking turns.
- Historical `.result.md` envelopes and `.json` payloads from old clients are not deleted.
  `result` prefers an old envelope when present; after a blocking resume it may be stale.
  Use the current command result for that turn, or `result <ref> --full` for the reply log.

## Configuration

Every value is an `EINHERJAR_*` environment override with a hosted default:

| Variable | Meaning |
|---|---|
| `EINHERJAR_BASE_URL` | The registry server |
| `EINHERJAR_ISSUER` | The OAuth issuer |
| `EINHERJAR_CLIENT_ID` | The registered native client id |
| `EINHERJAR_REDIRECT_URI` | The registered loopback callback |
| `EINHERJAR_PROJECT_MCP_URL` | The coding overlay an awakening fetches its procedure from |
| `EINHERJAR_PLATFORM` | Force `opencode` or `claude` instead of detecting the harness |
| `EINHERJAR_CONFIG_DIR` | Where the local state above lives |
| `EINHERJAR_MODEL_<ALIAS>` | Map a bare model alias to a provider-qualified name |

## License

Licensed under the Apache License 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
