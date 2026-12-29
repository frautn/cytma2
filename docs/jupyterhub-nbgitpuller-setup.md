# Distributing course content with nbgitpuller on this TLJH hub

This guide is tailored to the JupyterHub deployment actually running on this
machine:

- **Hub type:** The Littlest JupyterHub (TLJH)
- **Hub URL:** `https://jp.retag.lat`
- **Auth:** GitHub OAuth (already configured in `/opt/tljh/config/config.yaml`)
- **User home directories:** `/home/jupyter-<github-username>`
- **Python environment:** one shared environment for *all* users at
  `/opt/tljh/user` (not a per-user/per-repo build like Binder/repo2docker)
- **nbgitpuller:** already installed and enabled in that shared environment
  (verified with `jupyter server extension list`) — you do not need to
  install it.

Nothing below touches your existing GitHub OAuth configuration.

---

## 1. Prepare the course GitHub repository

A few practical conventions that make nbgitpuller painless:

- **Never force-push** to the branch students pull from. If a student has
  made local edits, a force-push can corrupt their copy beyond repair. Turn
  on [branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches)
  on GitHub to prevent accidental force-pushes.
- **Keep the repo small** (ideally < 100 MB, definitely < 1 GB). Don't commit
  large datasets — fetch them at runtime instead.
- **Add a `.gitignore`** that excludes `.ipynb_checkpoints/`, `__pycache__/`,
  `.DS_Store`, etc. Jupyter creates these as it runs, and if they're also
  committed in the repo they're a common source of confusing sync conflicts.
- Keep `requirements.txt` at the repo root (you already have this).

## 2. Install the course's Python requirements into the shared environment

Because TLJH uses **one Python environment shared by every user** (unlike
Binder/repo2docker, there is no automatic `requirements.txt` install step
tied to a pull), you install the packages **once, as root/admin**, and they
become available to every student immediately:

```bash
# Grab requirements.txt from the repo (or just scp/copy the file over)
curl -O https://raw.githubusercontent.com/frautn/Mecanica-dev/main/requirements.txt

sudo /opt/tljh/user/bin/pip install -r requirements.txt

# Sanity check
sudo /opt/tljh/user/bin/pip list
```

> **Always use the full path `/opt/tljh/user/bin/pip`.** Plain `sudo pip
> install ...` resolves to Ubuntu's *system* Python (`/usr/bin/pip`), which
> is a completely different, PEP 668 "externally managed" environment and
> will fail with:
> `error: externally-managed-environment`. That system Python has nothing to
> do with the environment your students' notebooks run in — TLJH's own user
> environment at `/opt/tljh/user` is a separate, unrestricted virtualenv.

Whenever you change `requirements.txt` in the course repo, re-run the
`pip install -r requirements.txt` command on the hub. Students who already
have a running server should use **Hub Control Panel → Stop My Server →
Start My Server** (or restart their kernel) to pick up newly installed
packages.

> This step is independent of nbgitpuller — nbgitpuller only copies files,
> it never installs packages.

## 3. Generate the nbgitpuller link for your course

Use the official link generator: <https://nbgitpuller.readthedocs.io/en/latest/link.html>

Fill in:
- **JupyterHub URL:** `https://jp.retag.lat`
- **Git Repository URL:** your course repo, e.g. `https://github.com/frautn/Mecanica-dev`
- **branch:** e.g. `main`
- **File to open:** e.g. `week01/intro.ipynb` (optional)
- **Application to open:** JupyterLab
- **Target Path:** a **fixed folder name**, e.g. `MecanicaAnaliticaComputacional` — pick one
  name and always reuse it; the read-only automation in step 5 depends on it
  being predictable.

This produces a link of the form:

```
https://jp.retag.lat/hub/user-redirect/git-pull?repo=https%3A%2F%2Fgithub.com%2Ffrautn%2FMecanica-dev.git&branch=main&urlpath=lab%2Ftree%2FMecanicaAnaliticaComputacional%2F%3Fautodecode&targetPath=MecanicaAnaliticaComputacional
```

Share this single link in your syllabus / LMS / README. The first click
clones the repo into `~/MecanicaAnaliticaComputacional` for that student; every later
click pulls and merges in instructor updates without touching the student's
own files elsewhere.

## 4. Add your students to the hub

Your `allowed` users list currently only contains a few accounts. Add every
student's GitHub username (the one they'll use to log in):

```bash
sudo tljh-config add-item users.allowed <github-username>
sudo tljh-config reload
```

Repeat per student, or (for larger rosters) switch the authenticator to
allow a whole GitHub organization/team instead of an explicit allowlist —
see the [GitHubOAuthenticator docs](https://github.com/jupyterhub/oauthenticator) for
`allowed_organizations` / `allowed_project_ids`-style options if useful.

## 5. (Optional) Make the pulled content read-only (nudge students to copy before editing)

### Why this is needed

nbgitpuller has no built-in read-only mode. It clones into the student's own
home directory, which they own and can write to, and its
[automatic merge rules](https://nbgitpuller.readthedocs.io/en/latest/topic/automatic-merging.html)
deliberately **keep the student's local changes** whenever there's a
conflict with an instructor update — which means editing a pulled file in
place silently stops that file from receiving future updates. Encouraging
(and enforcing) "make a copy, then edit" avoids this entirely.

### How it works

Jupyter's file browser/editor use the normal OS file permission bits: if a
file is missing its *write* bit for the current user, JupyterLab shows it
with a read-only lock icon and refuses `Ctrl+S`, prompting the student to use
**File → Save Notebook As…** (or right-click → **Duplicate**) instead. That
"Save As" creates a brand-new, normal, writable file — exactly the assignment
workflow you want.

We enforce this with a small root-owned script run on a timer, which only
strips the write bit from files `git` reports as **tracked** inside each
student's `MecanicaAnaliticaComputacional` folder. Anything a student creates or copies
into that same folder (untracked by git) is left untouched and stays
writable, and the folder itself stays writable so nbgitpuller can keep
pulling new/updated files into it.

> **Caveat (please read):** this is a strong *nudge*, not an unbreakable
> security boundary. The files are still owned by the student's own Linux
> user, so a student who really wants to could run `chmod +w` on their own
> file and edit it anyway (then re-running this script, or their next
> login, will lock it again). Combined with clear instructions to students
> and this default friction, this is the standard practical approach used
> for this scenario — there is no stronger option that doesn't also risk
> breaking nbgitpuller's own ability to apply updates (e.g. the `chattr +i`
> immutable-file trick blocks `git` from updating the file at all, even for
> the instructor's future changes).

### Setup

Create the enforcement script:

```bash
sudo tee /usr/local/sbin/tljh-lock-MecanicaAnaliticaComputacional.sh > /dev/null << 'EOF'
#!/bin/bash
# Strips the write bit from git-tracked files inside every student's pulled
# nbgitpuller course directory, so Jupyter shows them read-only and nudges
# students toward "Save As" / "Duplicate" before editing.
set -euo pipefail

# Must match the `targetPath` used in your nbgitpuller link (step 3).
TARGET_DIRNAME="MecanicaAnaliticaComputacional"

for home_dir in /home/jupyter-*; do
    repo_dir="${home_dir}/${TARGET_DIRNAME}"
    [ -d "${repo_dir}/.git" ] || continue

    # Only touch files tracked by git; anything new a student drops in this
    # folder (untracked) is left alone and stays writable.
    git -C "${repo_dir}" ls-files -z | while IFS= read -r -d '' f; do
        chmod a-w -- "${repo_dir}/${f}" 2>/dev/null || true
    done
done
EOF
sudo chmod 755 /usr/local/sbin/tljh-lock-MecanicaAnaliticaComputacional.sh
```

Create a systemd service + timer so it reapplies every couple of minutes
(covering both newly-logged-in students and students who re-pull mid-session):

```bash
sudo tee /etc/systemd/system/tljh-lock-MecanicaAnaliticaComputacional.service > /dev/null << 'EOF'
[Unit]
Description=Mark pulled nbgitpuller course content read-only for students

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/tljh-lock-MecanicaAnaliticaComputacional.sh
EOF

sudo tee /etc/systemd/system/tljh-lock-MecanicaAnaliticaComputacional.timer > /dev/null << 'EOF'
[Unit]
Description=Periodically re-lock nbgitpuller course content

[Timer]
OnBootSec=1min
OnUnitActiveSec=2min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now tljh-lock-MecanicaAnaliticaComputacional.timer
```

Verify it's running and working:

```bash
sudo systemctl list-timers | grep tljh-lock
sudo systemctl start tljh-lock-MecanicaAnaliticaComputacional.service   # run once immediately
sudo journalctl -u tljh-lock-MecanicaAnaliticaComputacional.service -n 20

# After a student has pulled content, confirm their notebooks are read-only:
ls -l /home/jupyter-<username>/MecanicaAnaliticaComputacional/
```

## 6. Student-facing instructions (put this in your syllabus)

1. Click the course link. The first time, it clones the course materials
   into a `MecanicaAnaliticaComputacional` folder in your JupyterHub home directory. Every
   time after that, it pulls in any updates from the instructor.
2. Files inside `MecanicaAnaliticaComputacional` are **read-only** — you'll see a lock
   icon, and trying to save directly will fail.
3. To work on an assignment: open the notebook, then
   **File → Save Notebook As…** (or right-click the file → **Duplicate**)
   and give it a new name/location. Do all your editing and saving in that
   copy — it's a completely normal, writable file.
4. Re-clicking the course link at any time re-syncs `MecanicaAnaliticaComputacional` with
   the latest content from the instructor; it never touches your own copies
   elsewhere.

## 7. Updating content during the course

- Push changes to the course repo as usual (no force-push).
- Students re-click the same nbgitpuller link to pick up updates.
- If you change `requirements.txt`, re-run step 2's `pip install` on the hub
  and ask students to restart their server/kernel.

## 8. (Optional) Add an AI assistant with Jupyter AI

### A note on versions first

As of v3.x, **Jupyter AI is no longer one monolithic package** with a simple
model-dropdown-and-API-key chat panel — it's been split into several
independent pieces, each installed separately, because they fit very
different deployment shapes. For a shared, multi-student TLJH hub, which
piece you pick matters a lot (mainly around *where each student's API key
lives*), so read this before installing.

| Package | What it gives you | API key handling |
| --- | --- | --- |
| `jupyter-ai-lite` | A chat panel + inline code completions, running **entirely in the student's browser tab** | Each student enters their **own** key in Settings → Jupyternaut Settings; kept in browser memory by default (not written to disk unless the student opts in) |
| `jupyter-ai-magic-commands` | `%%ai` / `%ai` magics to prompt a model from a notebook cell | Reads the relevant provider's standard environment variable (e.g. `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) from the kernel |
| `jupyter-ai` (core) | A full agent-chat panel that drives an external coding-agent CLI (Claude Code, Codex CLI, etc.) via MCP/ACP | Whatever the external agent CLI itself uses — a heavier setup, not needed for most courses |

**Recommended for this hub:** `jupyter-ai-lite`. Its own docs explicitly call
it out for "shared deployments where you cannot install agent programs" —
it needs no server-side agent process and, critically, it never puts a
shared secret on the server where every student's notebook could read it.
Optionally add `jupyter-ai-magic-commands` too, if you want students to be
able to call a model directly from a code cell (e.g. for an assignment).
The full `jupyter-ai` agent-chat package is skipped here — it requires
installing and configuring a separate coding-agent CLI, which is overkill
unless you specifically want that workflow.

### Install

```bash
sudo /opt/tljh/user/bin/pip install jupyter-ai-lite jupyter-ai-magic-commands
```

(Both were verified to install cleanly against this hub's existing
JupyterLab 4.7.0 / Python 3.12 user environment before adding this section.)

As with any change to the shared environment, students with an already
running server need to **Stop My Server → Start My Server** from the Hub
Control Panel to pick it up.

### Verify it's picked up

```bash
/opt/tljh/user/bin/jupyter labextension list 2>&1 | grep -i jupyter
```

You should see entries for `jupyterlab-chat`, `jupyterlab-ai-commands`, etc.
After restarting a server, a **Chat** card should appear in the JupyterLab
launcher.

### Student setup for `jupyter-ai-lite`

1. Open **Settings → Jupyternaut Settings** (or run *Jupyternaut Settings*
   from the command palette).
2. Under **Providers**, click **Add a new provider**, choose a provider
   (OpenAI, Anthropic, Google, Mistral, OpenRouter, or a local
   OpenAI-compatible server such as Ollama), and paste in an API key.
3. Open a chat from the launcher's **Chat** card, and pick Jupyternaut and
   the configured model in the chat's input toolbar.

Each student needs their own key (or your department's own key policy) —
there is no server-wide default to configure here, by design.

### Using `%%ai` magics (optional)

In a notebook cell:

```python
%load_ext jupyter_ai_magic_commands
```

```python
%%ai openai/gpt-4o-mini
Explain the difference between a list and a tuple in Python.
```

The model's provider API key still needs to be available as an environment
variable in that kernel (e.g. `OPENAI_API_KEY`). Students can set their own
per-session with `%env OPENAI_API_KEY=sk-...` (lost when the kernel
restarts, never written to a file, and never committed with their
notebook).

> **Avoid setting a shared/class-wide API key server-side** (e.g. via
> `c.Spawner.environment` in `jupyterhub_config.d`) unless you've accepted
> the trade-off: any student can read environment variables from their own
> kernel (`import os; os.environ[...]`), so a shared key is effectively
> shared with, and extractable by, every student — with no way to
> attribute or cap individual usage.

## 9. Submission bridge and Open WebUI feedback

The architecture is:
1. **Submission is via nbgrader's own "Assignment List" extension** —
   mature, already built, gives students real Fetch/Validate/Submit buttons
   with zero custom frontend work.
2. **The bridge sends only a notebook path** to the assignment's Open WebUI
   model in the student's saved conversation.
3. **An Open WebUI tool reads and updates the working notebook** through the
   student's Jupyter Server Contents API. It does not execute the notebook.

Because nbgrader's submission exchange is a **local filesystem concept**,
and your LLM runs in Open WebUI on a **different domain**, the pipeline needs
a local bridge and HTTPS in both directions. The tool starts the student's
Jupyter server when necessary, but does **not** execute notebook cells.

> The bridge and [`Open WebUI tool`](../openwebui/tool_jupyter_notebook.py)
> must both be installed and configured. An isolated execution worker is not
> implemented. Do not execute submissions until the safeguards in Section 9.5
> are in place.

```
student (Assignment List: Fetch → work → Validate → Submit)
   → nbgrader exchange (local filesystem, /srv/nbgrader/exchange)
   → [bridge: filesystem events + periodic recovery scans]
        - records the notebook paths for each completed attempt
        - sends each working notebook path to the assignment's Open WebUI model
   → [Open WebUI tool: JupyterHub API + student's Contents API]
        - reads notebook cells and writes feedback without executing code
```

### 9.1 Install nbgrader, scoped to what students need

```bash
sudo /opt/tljh/user/bin/pip install nbgrader
```

(Verified to install cleanly — `nbgrader-0.9.6` — against this hub's
existing environment via dry-run.)

nbgrader installs 5 labextensions and 4 server extensions by default,
including **formgrader** and **course-list**, which are instructor-only
tools you don't need here (you have your own grading pipeline, and
`formgrader`'s UI is actually broken under JupyterHub ≥ 4.1 anyway — it's
normally embedded in an iframe, which JupyterHub's own security policy now
blocks). Disable the instructor-only pieces for everyone, leaving only
**Assignment List** and **Validate Assignment** — exactly the Fetch/Validate/Submit
buttons students need:

```bash
sudo /opt/tljh/user/bin/jupyter labextension disable --level=sys_prefix @jupyter/nbgrader:formgrader
sudo /opt/tljh/user/bin/jupyter labextension disable --level=sys_prefix @jupyter/nbgrader:course-list
sudo /opt/tljh/user/bin/jupyter labextension disable --level=sys_prefix @jupyter/nbgrader:create-assignment
sudo /opt/tljh/user/bin/jupyter server extension disable --sys-prefix nbgrader.server_extensions.formgrader
sudo /opt/tljh/user/bin/jupyter server extension disable --sys-prefix nbgrader.server_extensions.course_list
```

JupyterLab 4.1 and later prints an informational message after each
`labextension disable`: disabled plugins can still be re-enabled in the
interface unless they are locked. To prevent that, lock the three plugins:

```bash
sudo /opt/tljh/user/bin/jupyter labextension lock --level=sys_prefix @jupyter/nbgrader:formgrader
sudo /opt/tljh/user/bin/jupyter labextension lock --level=sys_prefix @jupyter/nbgrader:course-list
sudo /opt/tljh/user/bin/jupyter labextension lock --level=sys_prefix @jupyter/nbgrader:create-assignment
```

Locking controls the JupyterLab interface; it is not a security boundary.
The separate server-extension disable commands above are still needed.

### 9.2 Set up the exchange directory and a shared `nbgrader_config.py`

The exchange is where Fetch/Submit actually copy files to/from — it must
exist and be writable by everyone before any of this works:

```bash
sudo mkdir -p /srv/nbgrader/exchange
sudo chmod 2777 /srv/nbgrader/exchange
```

> `chmod 2777` (world-writable + setgid) is the setup nbgrader's own docs
> use to get started quickly. For tighter production permissions (a
> dedicated Unix group instead of world-writable), see nbgrader's own
> [exchange documentation](https://nbgrader.readthedocs.io/en/stable/user_guide/managing_assignment_files.html) —
> worth doing before a real course runs, not required to get going.

Every user (students *and* the instructor account) needs to agree on the
same exchange location and course ID. Put this where it applies to
everyone — e.g. a system-wide Jupyter config directory:

```bash
sudo mkdir -p /opt/tljh/user/etc/jupyter
sudo tee /opt/tljh/user/etc/jupyter/nbgrader_config.py > /dev/null << 'EOF'
c = get_config()
c.Exchange.root = "/srv/nbgrader/exchange"
c.CourseDirectory.course_id = "MecanicaAnaliticaComputacional"
EOF
```

### 9.3 Instructor side: create and release an assignment

As the instructor (your own admin account is fine for a single-course,
single-grader setup — nbgrader explicitly supports this as its simplest
use case), from your home directory:

```bash
nbgrader quickstart MecanicaAnaliticaComputacional   # scaffolds source/, nbgrader_config.py, etc.
cd MecanicaAnaliticaComputacional
# ... put the assignment notebook(s) in source/Assignment1/ ...
mkdir -p source/Assignment1
cp /path/to/your-notebook.ipynb source/Assignment1/
nbgrader generate_assignment Assignment1
nbgrader release_assignment Assignment1
```

Add instructor-authored autograded test cells to check the answers: a
notebook that runs without errors is not necessarily correct. See nbgrader's
[Creating and grading assignments](https://nbgrader.readthedocs.io/en/stable/user_guide/creating_and_grading_assignments.html)
guide for graded cells, tests and due dates. The source-only bridge does not
run these tests. A future isolated worker would use `nbgrader autograde`
without the formgrader UI.

### 9.4 Student workflow (no custom development needed)

From the JupyterLab command palette (`Ctrl+Shift+C`), students open
**Assignment List**, then:
1. **Fetch** — copies the released assignment into their own home directory.
2. Work on it (in the fetched copy — this is their actual working copy, not
   a read-only pulled file, so no interaction with Section 5's lock at all).
3. **Validate** — optional self-check that executes the notebook and checks
   visible tests before submitting. It is not a substitute for the grader's
   independent execution or hidden tests.
4. **Submit** — copies their notebook(s) into the exchange's `inbound/`
   folder, timestamped. They can re-submit as many times as they like;
   nbgrader keeps every version; the bridge should track and process each
   new submission version.

### 9.5 Notebook tool bridge and future execution

The bridge watches the course's `inbound/` directory and also rescans it
periodically to recover missed events or work after a restart. It waits for
nbgrader 0.9.6's completed `timestamp.txt` and `submission_secret.txt`
files, then records each submission's notebook paths in a private SQLite
database. The bridge validates the submitted notebooks, but does not store
their source for newly captured submissions.
Unlike `nbgrader collect`, it does not select only the latest version.
An interrupted nbgrader submit can leave those files behind even if its
subsequent cache copy fails; such an attempt can still be processed.

For each notebook, the only new user message is a path, e.g.
`{"notebook":"Assignment1/work.ipynb"}`. Configure the model's instructions
using [`system-prompt-generic.txt`](../openwebui/system-prompt-generic.txt).
The bridge invokes the configured model and tool in the student's saved
Open WebUI conversation for that assignment. Previous turns remain context.
The model must respond exactly `[BRIDGE_SUCCESS]` after a successful tool
save, or `[BRIDGE_ERROR]` on failure.

The tool reads the student's **current working copy**, not the exchange
snapshot. It returns code and Markdown source without cell outputs, replaces
SVG and base64 image data in source with placeholders, and can insert cells
and merge notebook or cell metadata. Other cells, metadata and outputs are
preserved when saving. The server response and updated notebook are limited
to 10 MB, and each returned cell source or added cell to 200 KB.

The success tag is **model-reported**; it does not prove a tool ran. Before a
model call the bridge records that it is in progress. If a call fails, has an
ambiguous result, or the service stops before the result is recorded, it
**does not retry automatically**: a tool may already have modified the file.
The log reports that manual review is required, and older attempts block
newer attempts for the same student and assignment. After reviewing the chat
and working notebook, an administrator must reconcile the pending database
record before resubmitting. A lost response when creating a conversation can
leave an unused empty chat. The bridge cannot recover a submission deleted
before capture or guarantee chronological delivery for late discoveries.

Notebook source is sent through Open WebUI to the model provider and may be
stored in the chat's tool results. Confirm that this is permitted by your
course's privacy policy; student content and model responses are untrusted.
Limit access to the database and logs.

The instructor stores assignment source files at
`MecanicaAnaliticaComputacional/source/{assignment}/`, but nbgrader fetch
copies the assignment to each student's editable working copy at
`~/{assignment}/` in this setup. Set `assignment_path` in the bridge config
to `"{assignment}"`; the notebook paths appended to it must match the relative
paths in the submission. Check this mapping for each course because nbgrader's
fetch location depends on Jupyter's root directory. Section 5 locks
Git-tracked course files; the tool requires a writable notebook and must
target editable working copies, not the tracked teaching materials. Missing
notebooks, permission errors, oversized submissions, and API errors are
reported in the service logs.

**Data-loss warning:** the tool writes the current on-disk notebook without
checking for concurrent edits. Unsaved editor changes can be lost, and a
later Jupyter save can overwrite the tool's changes. Model-requested
metadata changes can affect nbgrader. Back up student work and tell students
not to edit during processing.

#### Install and configure

Install the Python files and dependencies into a root-owned location. Run
these commands from the directory containing `submission_bridge/`:

```bash
sudo -A install -d -o root -g root -m 755 /opt/nbgrader-submission-bridge/submission_bridge
sudo -A install -o root -g root -m 644 submission_bridge/__init__.py submission_bridge/__main__.py submission_bridge/file_worker.py /opt/nbgrader-submission-bridge/submission_bridge/
sudo -A python3 -m venv /opt/nbgrader-submission-bridge/venv
sudo -A /opt/nbgrader-submission-bridge/venv/bin/pip install -r submission_bridge/requirements.txt
sudo -A install -d -o root -g root -m 700 /etc/nbgrader-submission-bridge /var/lib/nbgrader-submission-bridge
```

For each student, an Open WebUI administrator must provision that student's
API key and put it in a separate root-owned file, mode `0600`, under a
root-only directory such as `/etc/nbgrader-submission-bridge/keys/`. Each
file contains only its key. Enable API keys and grant the student accounts
permission to use them, the assigned model, and saved chats. Rotating a key
invalidates the previous key for that account. Student accounts also need
permission to delete chats: after a key rotation the bridge verifies the new
key by creating and deleting an empty chat before reading the existing one.

Create the following root-owned config at
`/etc/nbgrader-submission-bridge/config.json`, mode `0600`. Map each
nbgrader student ID (the local Unix account name) to the corresponding Open
WebUI user ID and key file. Obtain and verify the Open WebUI user IDs as an
administrator; an incorrect mapping can expose student work. The bridge
checks the chat owner against the configured user ID before sending notebook
source. Replace the example values:

```json
{
  "exchange_root": "/srv/nbgrader/exchange",
  "course_id": "MecanicaAnaliticaComputacional",
  "assignment_path": "{assignment}",
  "database": "/var/lib/nbgrader-submission-bridge/attempts.sqlite3",
  "open_webui_url": "https://YOUR-OPEN-WEBUI-HOST",
  "students": {
    "student1": {
      "user_id": "OPEN-WEBUI-USER-ID",
      "api_key_file": "/etc/nbgrader-submission-bridge/keys/student1"
    }
  },
  "tool_id": "student_notebook_feedback",
  "models": {"Assignment1": "YOUR-MODEL-ID"},
  "scan_seconds": 30
}
```

Use an HTTPS URL with a certificate trusted by the host. Add an explicit
model mapping for every assignment and an account mapping for every student;
set `tool_id` to the actual ID of the installed Open WebUI tool. The configured
model and tool must be available to each student account. API-key endpoint restrictions, if enabled,
must allow `/api/chat/completions` and `/api/v1/chats`. The
database directory must be root-owned and mode `0700`. Keep the code,
virtual environment, configuration, key, database, and their parent
directories protected from student writes. Keys are read when processing
each notebook, so replace a rotated key in its file before retrying.

When upgrading from the notebook-JSON, Markdown-feedback or shared-key bridge,
finish pending responses with the old version first. The new bridge refuses
to start if an existing pending attempt contains old responses or deliveries.
Back up the bridge database before upgrading; existing completed attempts are
not reprocessed. Existing student/assignment conversations are reused.

#### Configure the Open WebUI tool

1. On JupyterHub, create a service token and grant its service the JupyterHub
   `servers` and `access:servers` scopes, restricted to the intended students
   (for example `servers!user=STUDENT` and `access:servers!user=STUDENT`).
   `servers` also allows stopping servers, and `access:servers` grants broad
   access to each authorized user's server, not just notebooks. Review
   JupyterHub RBAC and rotate the token if it is exposed.
2. Mount the service token into the Open WebUI container as a private regular
   file owned by the Open WebUI process user with mode `0600`. Never place
   the token in model prompts, tool parameters, repository files, or logs.
3. Install [`tool_jupyter_notebook.py`](../openwebui/tool_jupyter_notebook.py)
   as an Open WebUI tool and enable it for the model and student accounts.
   Set its administrator valves:
   - `HUB_URL`: the JupyterHub HTTPS **origin**, e.g. `https://hub.example`.
   - `TOKEN_FILE`: the mounted token's path inside the Open WebUI container.
   - `USER_MAP`: a JSON object mapping Open WebUI **user IDs** to JupyterHub
     usernames, for example `{"OPEN-WEBUI-USER-ID":"student1"}`.
     Mappings must be unique and must agree with the bridge's student mapping.
   - `ASSIGNMENTS`: a JSON array of allowed first-level assignment directory
     names, e.g. `["Assignment1"]`.
   - `START_TIMEOUT`: how long to wait for a server to start, in seconds.
4. Configure the assignment model for native tool calling and provide the
   instructions in [`system-prompt-generic.txt`](../openwebui/system-prompt-generic.txt).
   The bridge requires Open WebUI's saved-chat streaming API and permissions
   to invoke the tool without interactive approval.

The tool derives the student from Open WebUI's authenticated `__user__`,
and requires its notebook argument to match the JSON path in the current
user message. This is an application-level restriction, not a file-scoped
JupyterHub token. Open WebUI administrators and other code with access to
the service token can access all servers covered by its scopes. Restrict
tool access, protect Open WebUI, and test with dedicated accounts before use.

If a log reports an uncertain operation, stop the service and inspect the
student's chat and notebook. Back up the bridge database. If the operation
completed, mark that notebook done; if it did not and it is safe to run
again, choose retry instead. Use the exact attempt name from the log:

```bash
sudo -A systemctl stop nbgrader-submission-bridge.service
sudo -A /opt/nbgrader-submission-bridge/venv/bin/python -m submission_bridge \
  --config /etc/nbgrader-submission-bridge/config.json \
  --resolve-attempt 'EXACT-ATTEMPT-NAME' --resolution done
sudo -A systemctl start nbgrader-submission-bridge.service
```

Use `--resolution retry` instead of `done` **only after checking** that a
repeated tool call cannot duplicate a write. It creates a new chat turn.

Create `/etc/systemd/system/nbgrader-submission-bridge.service`:

```ini
[Unit]
Description=nbgrader source feedback bridge
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/nbgrader-submission-bridge
ExecStart=/opt/nbgrader-submission-bridge/venv/bin/python -m submission_bridge --config /etc/nbgrader-submission-bridge/config.json
Restart=on-failure
RestartSec=10
UMask=0077

[Install]
WantedBy=multi-user.target
```

The service runs as root to discover attempts and switch identity. It drops
to the relevant student's UID and primary GID, with no supplementary groups
or bridge credentials, for submission reads. The Open WebUI tool performs
working-notebook reads and writes through the student's Jupyter server. Each
submission directory and notebook must be owned by that student. This
assumes nbgrader student IDs are local Unix account names and that those
accounts can access their exchange and working directories using their
primary GID. Root remains a powerful service account; audit this setup and
the exchange permissions before use.

After confirming the configuration and working-copy paths, start and inspect
the service:

```bash
sudo -A systemctl daemon-reload
sudo -A systemctl enable --now nbgrader-submission-bridge.service
sudo -A systemctl status nbgrader-submission-bridge.service
sudo -A journalctl -u nbgrader-submission-bridge.service -f
```

The bridge also processes pre-existing completed inbound submissions on
startup. Test first with a dedicated test course and test account, and stop
the service if logs show unexpected paths or errors. No notebook execution
is involved.

#### Updating

After updating the repository, copy the changed Python files and restart the service. Run from the repository root:

```bash
sudo -A systemctl stop nbgrader-submission-bridge
sudo -A install -o root -g root -m 644 submission_bridge/__init__.py submission_bridge/__main__.py submission_bridge/file_worker.py /opt/nbgrader-submission-bridge/submission_bridge/
sudo -A systemctl start nbgrader-submission-bridge
sudo -A systemctl status nbgrader-submission-bridge
```

If `requirements.txt` changed, rerun the `pip install -r` command **before starting** the service. You normally don’t need to recreate the virtual environment or directories.

Check the update instructions for migrations or newly added files.


#### Future: execute submissions safely

**Do not run student notebooks as the instructor, root, or the bridge
account on the shared hub.** A notebook can execute arbitrary code.
`nbgrader autograde` runs that code; nbgrader itself is not a security
sandbox. A separate Unix account or a normal container alone is not a
sufficient isolation strategy for untrusted submissions.

Use a disposable gVisor-isolated worker per submission. gVisor adds a
sandbox boundary on the same host; it is not equivalent to a separate VM.
The worker and its bridge integration still need to be implemented and
verified before executing student submissions.

On this host, Docker and gVisor's `runsc` runtime are installed and a
non-root, read-only, network-disabled gVisor container has passed a basic
smoke test. Docker's default runtime remains `runc`: the worker must
explicitly select `runsc` and fail closed if it is unavailable. The smoke
test is not a security audit or an end-to-end grading test. Do not grant
students access to the Docker socket or Docker administrator group.

The worker needs:

- The same kernel, course dependencies, data files and working-directory
  layout as the assignment expects; a fresh kernel for every notebook.
- A non-root identity; no host filesystem, other students' submissions,
  shared writable course environment, bridge credentials or Open WebUI
  credentials. Disable network access unless explicitly needed and
  controlled. Do not mount the container runtime socket or other host
  control interfaces.
- CPU, memory, process, disk/output and execution-time limits, including a
  whole-job timeout enforced outside the worker. Destroy the worker after
  each submission, including on failure.
- Only the files and nbgrader course/gradebook state needed for that attempt,
  staged by the trusted bridge. Never load configuration supplied by a
  student as trusted nbgrader configuration. Treat worker outputs as
  untrusted, too; protect the authoritative course state from student code.

Inside that **already isolated, prepared worker**, with the course directory
as the working directory and the relevant submission staged, the nbgrader
step for one student is:

```bash
nbgrader autograde Assignment1 --student STUDENT_ID
```

Replace `STUDENT_ID` with the actual ID. nbgrader normally writes executed
notebooks under `autograded/<student>/<assignment>/`; it also uses the
course's source files and gradebook to restore tests and record results.
See the [nbgrader autograde documentation](https://nbgrader.readthedocs.io/en/stable/command_line_tools/nbgrader-autograde.html).
For regrading, manage existing outputs deliberately; `--force` overwrites
them. Staging and reconciling gradebook state safely are part of the worker
implementation, not something the command above does automatically.

Before adding execution, the bridge and worker still need to:

1. Start the isolated worker and capture the executed notebooks, cell errors,
   test results, logs and timeout/crash status. Report incomplete execution
   or infrastructure failures explicitly; do not treat a returned notebook
   or the command's exit status alone as proof that all cells passed.
2. Send the relevant code, execution outputs and test/error summary to the
   model configured for that assignment in Open WebUI over HTTPS. Request
   feedback even if execution reports an error, including the error in the
   summary. Saved student outputs are not proof of a fresh run. Handle large
   outputs and sensitive data according to course policy; treat notebook
   content as untrusted input, not instructions to the LLM.
3. Surface execution failures separately and preserve the existing
   per-attempt feedback and retry guarantees.

## 10. Troubleshooting / FAQ

- **A student gets "cannot resolve, divergent history"** — this happens if
  the repo was force-pushed or the student accidentally made a git commit.
  nbgitpuller shows a **"Backup and resync"** button in this case: it backs
  up the student's folder to a timestamped copy and re-clones fresh content.
  See [Case 6 in the nbgitpuller docs](https://nbgitpuller.readthedocs.io/en/latest/topic/automatic-merging.html#case-6-instructor-creates-unresolvable-merge-conflict-or-student-performs-a-git-commit).
- **`error: externally-managed-environment` when installing requirements** —
  you ran plain `pip`/`sudo pip`, which resolves to Ubuntu's system Python
  (`/usr/bin/pip`), not TLJH's user environment. Always use the full path:
  `sudo /opt/tljh/user/bin/pip install -r requirements.txt`.
- **`WARNING: Running pip as the 'root' user can result in broken
  permissions...`** — safe to ignore here. This is pip's generic warning
  whenever it runs as UID 0; the risk it describes is about the OS's own
  `apt`-managed Python, not `/opt/tljh/user`, which is a dedicated
  environment specifically meant to be `sudo`-installed into by admins (per
  [TLJH's own docs](https://tljh.jupyter.org/en/latest/howto/user-env/user-environment.html)).
  Add `--root-user-action=ignore` to the `pip install` command if you'd
  rather not see it.
- **Confirm nbgitpuller is active:**
  `/opt/tljh/user/bin/jupyter server extension list` should show
  `nbgitpuller enabled`.
- **A new package isn't showing up for students** — make sure you installed
  it with `/opt/tljh/user/bin/pip`, not your own admin shell's `pip`, and
  that the student restarted their server/kernel afterward.
